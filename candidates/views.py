from rest_framework import viewsets, permissions
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework.exceptions import ValidationError, NotFound
from rest_framework.filters import SearchFilter, OrderingFilter
from django_filters.rest_framework import DjangoFilterBackend
from django.utils import timezone
from django.db.models import Q
import logging
from common.task_queue import TASK_QUEUE

from django.conf import settings
from accounts.email_utils import send_org_email
from candidates.models import (
    Candidate, Application, CandidateStatus,
    ClientSubmission, SubmissionStatus, InterviewSchedule,
    ManagerReviewStatus, ApplicationHistory,
)
from candidates.serializers import (
    CandidateListSerializer, CandidateDetailSerializer,
    ApplicationListSerializer, ApplicationDetailSerializer,
    InterviewScheduleSerializer, ClientSubmissionSerializer,
)
from candidates.filters import CandidateFilterSet, ApplicationFilterSet
from jobs.models import Job, Stage
from accounts.models import UserRole
from audit.utils import log_action
from candidates.tasks import (
    simulate_client_submission_email, simulate_resume_submission_notification, simulate_interview_reminder,
    send_interview_approval_request_email, send_interview_approval_result_email,
    simulate_client_interview_details_email, send_attendance_update_email
)
from common.permissions import IsAdminOrManager, IsAdmin

logger = logging.getLogger(__name__)

class CandidateViewSet(viewsets.ModelViewSet):
    filter_backends  = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_class  = CandidateFilterSet
    search_fields    = [
        'candidate_name', 'email', 'contact', 'current_profile', 
        'current_company', 'current_location', 'education'
    ]
    ordering_fields  = ['candidate_name', 'created_at', 'experience']
    ordering         = ['-created_at']

    def get_serializer_class(self):
        if self.action == 'list':
            return CandidateListSerializer
        return CandidateDetailSerializer

    def get_permissions(self):
        """
        RBAC via common.permissions + role-scoped QS (updated for recruiter visibility).
        Recruiters can list/create/parse/upload for full pool + their assigned-job candidates.
        Destroy restricted to admin only.
        """
        if self.action in ['list', 'retrieve', 'create', 'update', 'partial_update',
                           'parse_resume', 'upload_resume', 'mark_duplicate', 'unmark_duplicate',
                           'add_and_apply', 'bulk_apply', 'bulk_add_and_apply']:
            return [permissions.IsAuthenticated()]
        if self.action == 'destroy':
            return [IsAdmin()]
        return [IsAdminOrManager()]

    def get_queryset(self):
        user = self.request.user
        return Candidate.objects.filter(
            is_deleted=False,
            organization=user.organization
        )

    def perform_create(self, serializer):
        from .utils import _find_existing_candidate
        email = serializer.validated_data.get('email')
        contact = serializer.validated_data.get('contact')
        existing = _find_existing_candidate(
            email=email,
            phone=contact,
            organization=self.request.user.organization
        )
        candidate = serializer.save(
            uploaded_by=self.request.user,
            organization=self.request.user.organization,
            is_duplicate=bool(existing),
            duplicate_of=existing if existing else None
        )
        log_action(self.request.user, 'created', 'Candidate', candidate.id, f"Created candidate '{candidate.candidate_name}'")
        # Notifications are now handled by the background parsing task or bulk upload view
        # after candidate details are actually populated.

    def perform_update(self, serializer):
        candidate = serializer.save()
        log_action(self.request.user, 'updated', 'Candidate', candidate.id, f"Updated candidate '{candidate.candidate_name}'")
        
        # Sync fields to all related applications so the tracker stays updated
        candidate.applications.update(
            current_ctc=candidate.current_ctc,
            expected_ctc=candidate.expected_ctc,
            notice_period=candidate.notice_period
        )

    def perform_destroy(self, instance):
        instance.is_deleted = True
        instance.deleted_at = timezone.now()
        instance.save()
        log_action(self.request.user, 'deleted', 'Candidate', instance.id, f"Deleted candidate '{instance.candidate_name}'")

    @action(detail=False, methods=['delete'], url_path='bulk-delete')
    def bulk_delete(self, request):
        """Bulk soft-delete candidates."""
        candidate_ids = request.data.get('candidate_ids', [])
        if not isinstance(candidate_ids, list) or not candidate_ids:
            return Response({"error": "candidate_ids must be a non-empty list."}, status=400)

        candidates = Candidate.objects.filter(
            id__in=candidate_ids,
            organization=self.request.user.organization,
            is_deleted=False
        )
        
        count = candidates.count()
        if count == 0:
            return Response({"error": "No valid candidates found to delete."}, status=404)

        candidates.update(is_deleted=True, deleted_at=timezone.now())
        log_action(
            self.request.user, 'deleted', 'Candidate', None,
            f"Bulk deleted {count} candidates"
        )
        return Response({"message": f"Successfully deleted {count} candidates."}, status=200)

    @action(detail=True, methods=['post'], url_path='upload-resume', parser_classes=[MultiPartParser, FormParser])
    def upload_resume(self, request, pk=None):
        """
        Upload / replace resume for an existing candidate and automatically update candidate
        information from the newly parsed CV.
        Pass `overwrite_fields=false` if you only want to fill empty fields.
        """
        from pathlib import Path

        candidate = self.get_object()
        if 'resume' not in request.FILES:
            raise ValidationError({"error": "No file provided"})

        resume_file = request.FILES['resume']
        ext = Path(getattr(resume_file, 'name', '')).suffix.lower()
        if ext not in {'.pdf', '.doc', '.docx'}:
            raise ValidationError({"error": f"Unsupported file type '{ext}'. Allowed: PDF, DOC, DOCX."})

        overwrite_raw = request.data.get('overwrite_fields', 'true')
        overwrite_fields = str(overwrite_raw).strip().lower() not in ('false', '0', 'no')

        parsed_data = {}
        updated = False
        updated_fields = []
        successful_parse = False

        try:
            from .utils import parse_resume_task
            parsed = parse_resume_task(
                resume_file, organization=request.user.organization
            )
            if isinstance(parsed, dict) and "error" not in parsed:
                parsed_data = parsed
                successful_parse = True
                mapping = {
                    'candidate_name': 'candidate_name',
                    'profile_name': 'profile_name',
                    'current_profile': 'current_profile',
                    'current_company': 'current_company',
                    'experience': 'experience',
                    'current_location': 'current_location',
                    'education': 'education',
                    'contact': 'contact',
                    'email': 'email',
                    'skills': 'skills',
                    'current_ctc': 'current_ctc',
                    'expected_ctc': 'expected_ctc',
                    'notice_period': 'notice_period',
                }
                placeholders = ('', 'Not provided', 'Not specified', '0 years')
                for pkey, mkey in mapping.items():
                    value = parsed.get(pkey)
                    if value in (None, '', [], {}, "Not provided", "Not specified", "0 years", 0, 0.0):
                        continue
                    if mkey == 'email' and isinstance(value, str):
                        value = value.strip().lower()
                    current_val = getattr(candidate, mkey, None)
                    is_empty = not current_val or str(current_val).strip() in placeholders or (isinstance(current_val, list) and len(current_val) == 0)
                    if overwrite_fields or is_empty:
                        if current_val != value:
                            setattr(candidate, mkey, value)
                            updated = True
                            updated_fields.append(mkey)
        except Exception as e:
            # Silent fallback - still upload the file
            parsed_data = {"parse_error": str(e)}

        # Rewind file pointer (parse_resume_task may have read it)
        try:
            resume_file.seek(0)
        except (AttributeError, OSError):
            pass

        candidate.resume = resume_file
        candidate.resume_file_name = resume_file.name
        candidate.save()

        # Enqueue background parsing only if synchronous parse did not succeed
        if not successful_parse:
            from .utils import background_parse_resume
            TASK_QUEUE.enqueue(
                background_parse_resume,
                request.user,
                str(candidate.id),
                str(request.user.organization.id)
            )
            logger.info(f"[TASK] Enqueued background parse for candidate {candidate.id} ({candidate.candidate_name})")

        log_detail = f"Replaced/uploaded resume for '{candidate.candidate_name}'"
        if updated_fields:
            log_detail += f" | Updated fields: {', '.join(updated_fields)}"
        log_action(
            self.request.user,
            'updated',
            'Candidate',
            candidate.id,
            log_detail
        )

        response_data = {
            "message": "Resume uploaded successfully. AI parsing queued in background.",
            "resume_file_name": candidate.resume_file_name,
            "ai_parsed": False,
            "background_parsing": True,
        }
        return Response(response_data)

    @action(detail=False, methods=['post'], url_path='parse-resume', parser_classes=[MultiPartParser, FormParser])
    def parse_resume(self, request):
        """Parse resume by creating a basic Candidate record immediately then enqueuing
        background_parse_resume via TASK_QUEUE (fire-and-forget). Returns acceptance
        immediately with candidate_id + background_parsing flag. AI enrichment, duplicate
        detection, and field updates happen asynchronously. Prevents blocking OpenAI calls
        on the API thread.
        """
        if 'resume' not in request.FILES:
            raise ValidationError({"error": "No resume file provided"})

        resume_file = request.FILES['resume']
        user = self.request.user
        organization = user.organization

        # Create basic candidate synchronously (resume saved immediately)
        candidate = Candidate.objects.create(
            candidate_name="Pending AI Parse",
            profile_name="Pending AI Parse",
            current_profile="Not provided",
            current_company="Not provided",
            experience="0 years",
            current_location="Not specified",
            education=[],
            contact="",
            email="",
            skills=[],
            resume=resume_file,
            resume_file_name=resume_file.name,
            organization=organization,
            uploaded_by=user,
        )

        # Enqueue background parsing + enrichment + org-scoped duplicate check
        from .utils import background_parse_resume
        TASK_QUEUE.enqueue(
            background_parse_resume,
            user,
            str(candidate.id),
            str(organization.id)
        )
        logger.info(f"[TASK] Enqueued background parse for new candidate {candidate.id} via parse-resume endpoint")

        log_action(
            user,
            'created',
            'Candidate',
            candidate.id,
            f"Created candidate via parse-resume (background parsing queued)"
        )
        # Email notification happens asynchronously in candidates.utils.background_parse_resume

        response_data = {
            "message": "Resume parsed and candidate created. AI enrichment queued in background.",
            "candidate_id": str(candidate.id),
            "resume_file_name": candidate.resume_file_name,
            "ai_parsed": False,
            "background_parsing": True,
        }
        return Response(response_data, status=201)

    @action(detail=False, methods=['post'], url_path='add-and-apply', parser_classes=[MultiPartParser, FormParser])
    def add_and_apply(self, request):
        """Unified endpoint to upload a resume, create a candidate profile, and link to a job application."""
        if 'resume' not in request.FILES:
            raise ValidationError({"error": "No resume file provided"})
        
        job_id = request.data.get('job_id')
        if not job_id:
            raise ValidationError({"error": "job_id is required"})
            
        try:
            job = Job.objects.get(id=job_id, organization=request.user.organization, is_deleted=False)
        except Job.DoesNotExist:
            raise ValidationError({"error": "Job not found"})
            
        resume_file = request.FILES['resume']
        user = request.user
        organization = user.organization
        
        # Parse fields from request
        import json
        def parse_json_field(field_name, default=[]):
            val = request.data.get(field_name)
            if isinstance(val, str):
                try:
                    return json.loads(val)
                except:
                    return [v.strip() for v in val.split(',') if v.strip()]
            return val if val else default

        candidate_name = request.data.get('candidate_name', 'Unnamed Candidate')
        email = request.data.get('email', '').strip().lower()
        contact = request.data.get('contact', '')
        current_profile = request.data.get('current_profile', 'Not provided')
        current_company = request.data.get('current_company', 'Not provided')
        current_location = request.data.get('current_location', 'Not specified')
        experience = request.data.get('experience', '0 years')
        education = parse_json_field('education', [])
        skills = parse_json_field('skills', [])

        parsed_data = {}
        try:
            from .utils import parse_resume_task
            parsed_data = parse_resume_task(resume_file, organization=organization)
            if not isinstance(parsed_data, dict) or "error" in parsed_data:
                parsed_data = {}
        except Exception:
            pass

        if candidate_name == 'Unnamed Candidate' or not candidate_name.strip():
            candidate_name = parsed_data.get("candidate_name") or parsed_data.get("name") or parsed_data.get("profile_name") or candidate_name
        if not email:
            email = (parsed_data.get("email") or "").strip().lower()
        if not contact:
            contact = parsed_data.get("contact") or parsed_data.get("phone_number") or parsed_data.get("phone") or ""
        if current_profile == 'Not provided' or not current_profile.strip():
            current_profile = parsed_data.get("current_profile") or parsed_data.get("title") or 'Not provided'
        if current_company == 'Not provided' or not current_company.strip():
            current_company = parsed_data.get("current_company") or parsed_data.get("current_employer") or 'Not provided'
        if current_location == 'Not specified' or not current_location.strip():
            current_location = parsed_data.get("current_location") or parsed_data.get("location") or 'Not specified'
        if experience == '0 years' or not experience.strip():
            experience = parsed_data.get("experience") or '0 years'
        if not education:
            ed = parsed_data.get("education")
            if isinstance(ed, (list, dict)): education = ed
        if not skills:
            skills = parsed_data.get("skills") or []
            
        if candidate_name == "Unnamed Candidate" or not candidate_name.strip():
            from pathlib import Path
            candidate_name = Path(getattr(resume_file, "name", "Unnamed Candidate")).stem
            
        try:
            resume_file.seek(0)
        except (AttributeError, OSError):
            pass

        from .utils import _find_existing_candidate
        existing = _find_existing_candidate(email=email, phone=contact, organization=organization)
        is_duplicate = bool(existing)
        duplicate_of = existing if is_duplicate else None

        candidate = Candidate.objects.create(
            candidate_name=candidate_name,
            profile_name=candidate_name,
            email=email,
            contact=contact,
            current_profile=current_profile,
            current_company=current_company,
            current_location=current_location,
            experience=experience,
            education=education,
            skills=skills,
            resume=resume_file,
            resume_file_name=resume_file.name,
            organization=organization,
            uploaded_by=user,
            is_duplicate=is_duplicate,
            duplicate_of=duplicate_of,
        )
        
        # Application fields
        synopsis = request.data.get('synopsis', '')
        current_ctc = request.data.get('current_ctc', '')
        expected_ctc = request.data.get('expected_ctc', '')
        notice_period = request.data.get('notice_period', '')
        
        # Get stage
        stage_id = request.data.get('current_stage_id')
        if stage_id:
            try:
                stage = Stage.objects.get(id=stage_id, job=job)
            except Stage.DoesNotExist:
                stage = job.stages.order_by('order').first()
        else:
            stage = job.stages.order_by('order').first()

        application = Application.objects.create(
            candidate=candidate,
            job=job,
            organization=organization,
            current_stage=stage,
            synopsis=synopsis,
            current_ctc=current_ctc,
            expected_ctc=expected_ctc,
            notice_period=notice_period,
            created_by=user,
        )

        # We parse synchronously now, so no need for background_parse_resume
        
        simulate_resume_submission_notification(application.id)
        
        log_action(user, 'created', 'Candidate', candidate.id, "Created candidate via add-and-apply")
        log_action(user, 'created', 'Application', application.id, f"Applied candidate to job '{job.title}' via add-and-apply")
        
        return Response(ApplicationDetailSerializer(application, context={'request': request}).data, status=201)

    def _build_tracker_preview_for_applications(self, applications, job):
        """
        Build tracker preview payload (columns, rows, colors, receiver) for a list of applications
        matching the job's client/team_member TeamMemberTrackerFormat, with safe fallback to default columns.
        """
        from clients.models import TeamMemberTrackerFormat

        client = job.client if job else None
        team_member_id = job.team_member_id if job else None

        tracker_receiver = None
        if client and team_member_id and isinstance(client.team_members, list):
            for tm in client.team_members:
                if isinstance(tm, dict) and str(tm.get('id')) == str(team_member_id):
                    tracker_receiver = {
                        "id": tm.get('id'),
                        "name": tm.get('name'),
                        "email": tm.get('email'),
                        "phone_number": tm.get('phone_number'),
                    }
                    break

        tracker_format = None
        if client:
            if team_member_id:
                tracker_format = TeamMemberTrackerFormat.objects.filter(
                    client_id=client.id,
                    team_member_id=str(team_member_id),
                    is_deleted=False,
                ).first()
            if not tracker_format:
                tracker_format = TeamMemberTrackerFormat.objects.filter(
                    client_id=client.id,
                    is_deleted=False,
                ).first()

        if tracker_format and tracker_format.columns:
            columns = tracker_format.columns
            header_color = tracker_format.header_color
            text_color = tracker_format.text_color
        else:
            columns = [
                'candidate_name', 'contact', 'email', 'current_profile',
                'experience', 'current_location', 'current_ctc', 'expected_ctc', 'notice_period'
            ]
            header_color = None
            text_color = None

        tracker_preview = []
        for idx, app in enumerate(applications):
            candidate = app.candidate
            row = {"application_id": str(app.id)}
            for col in columns:
                col_norm = col.strip().lower().replace(' ', '_')
                if col_norm in ['sr._no.', 'sr._no', 'sr_no.', 'sr_no', 'serial_no', 's._no.', 's_no', 's.no.', 's.no', 'sr', 'sr.no']:
                    row[col] = idx + 1
                elif col_norm in ['candidate_name', 'name', 'candidate', 'name_of_candidate']:
                    row[col] = candidate.candidate_name or ""
                elif col_norm in ['email', 'candidate_email_id', 'candidate_email', 'email_id', 'e-mail_id', 'e-mail']:
                    row[col] = candidate.email or ""
                elif col_norm in ['phone', 'contact', 'contacts', 'mobile_no.', 'mobile_no', 'mobile_number', 'mobile', 'contact_no.', 'contact_no']:
                    row[col] = candidate.contact or ""
                elif col_norm in ['total_experience', 'experience', 'total_exp', 'exp', 'total_years_of_exp', 'total_years_of_experience']:
                    row[col] = candidate.experience or ""
                elif col_norm in ['current_company', 'company', 'organization']:
                    row[col] = candidate.current_company or ""
                elif col_norm in ['current_designation', 'current_profile', 'designation', 'role', 'c._designation', 'c_designation']:
                    row[col] = candidate.current_profile or ""
                elif col_norm in ['current_ctc', 'ctc', 'cctc']:
                    val = app.current_ctc or candidate.current_ctc
                    row[col] = str(val) if val else ""
                elif col_norm in ['expected_ctc', 'ectc']:
                    val = app.expected_ctc or candidate.expected_ctc
                    row[col] = str(val) if val else ""
                elif col_norm in ['notice_period', 'notice']:
                    row[col] = app.notice_period or candidate.notice_period or ""
                elif col_norm in ['current_location', 'address', 'location']:
                    row[col] = candidate.current_location or ""
                elif col_norm == 'preferred_location':
                    row[col] = app.preferred_location or candidate.preferred_location or ""
                elif col_norm == 'hike':
                    row[col] = app.hike or candidate.hike or ""
                elif col_norm in ['position_applied_for', 'position', 'job_title']:
                    row[col] = app.job.title if app.job else ""
                elif col_norm == 'skills':
                    row[col] = ", ".join(candidate.skills) if isinstance(candidate.skills, list) else (candidate.skills or "")
                elif col_norm == 'education':
                    row[col] = ", ".join([e.get('degree', '') if isinstance(e, dict) else str(e) for e in candidate.education]) if isinstance(candidate.education, list) else (candidate.education or "")
                else:
                    custom_fields = app.tracker_custom_fields if isinstance(app.tracker_custom_fields, dict) else {}
                    row[col] = custom_fields.get(col, custom_fields.get(col_norm, ""))

                if isinstance(row.get(col), str) and row[col].strip().lower() == "not specified":
                    row[col] = ""

            tracker_preview.append(row)

        return {
            "columns": columns,
            "tracker_preview": tracker_preview,
            "header_color": header_color,
            "text_color": text_color,
            "tracker_receiver": tracker_receiver,
        }

    @action(detail=False, methods=['post'], url_path='bulk-apply')
    def bulk_apply(self, request):
        """
        Flow 1: Select multiple existing candidates and apply them to a job.
        Creates Applications (entering the standard approve/reject queue) and immediately returns
        the job's tracker format + editable tracker rows.
        """
        import uuid

        job_id = request.data.get('job_id')
        candidate_ids = request.data.get('candidate_ids', [])

        if not job_id:
            return Response({"error": "job_id is required."}, status=400)
        try:
            job_uuid = str(uuid.UUID(str(job_id)))
        except (ValueError, TypeError, AttributeError):
            return Response({"error": "job_id is not a valid UUID."}, status=400)

        if not isinstance(candidate_ids, list) or not candidate_ids:
            return Response({"error": "Provide a non-empty list of candidate_ids."}, status=400)

        valid_cand_uuids = []
        invalid_ids = []
        for raw_id in candidate_ids:
            try:
                valid_cand_uuids.append(str(uuid.UUID(str(raw_id))))
            except (ValueError, TypeError, AttributeError):
                invalid_ids.append(raw_id)

        if invalid_ids:
            return Response(
                {"error": "One or more candidate_ids are not valid UUIDs.", "invalid_ids": invalid_ids},
                status=400
            )

        user = request.user
        organization = user.organization

        job = Job.objects.select_related('client').filter(
            id=job_uuid, organization=organization, is_deleted=False
        ).first()
        if not job:
            return Response({"error": "Job not found."}, status=404)

        stage_id = request.data.get('current_stage_id')
        stage = None
        if stage_id:
            stage = Stage.objects.filter(id=stage_id, job=job).first()
        if not stage:
            stage = job.stages.order_by('order').first()

        synopsis = request.data.get('synopsis', '')
        current_ctc = request.data.get('current_ctc', '')
        expected_ctc = request.data.get('expected_ctc', '')
        notice_period = request.data.get('notice_period', '')

        candidates = list(
            Candidate.objects.filter(
                id__in=valid_cand_uuids,
                organization=organization,
                is_deleted=False,
            )
        )
        if not candidates:
            return Response({"error": "No valid candidates found."}, status=404)

        existing_cand_ids = set(
            str(cid) for cid in Application.objects.filter(
                job=job,
                candidate_id__in=[c.id for c in candidates],
                is_deleted=False,
            ).values_list('candidate_id', flat=True)
        )

        created_apps = []
        skipped = []
        errors = []

        for cand in candidates:
            if str(cand.id) in existing_cand_ids:
                skipped.append({
                    "candidate_id": str(cand.id),
                    "candidate_name": cand.candidate_name,
                    "reason": "Candidate already applied to this job."
                })
                continue

            try:
                app = Application.objects.create(
                    candidate=cand,
                    job=job,
                    organization=organization,
                    current_stage=stage,
                    synopsis=synopsis,
                    current_ctc=current_ctc or cand.current_ctc or '',
                    expected_ctc=expected_ctc or cand.expected_ctc or '',
                    notice_period=notice_period or cand.notice_period or '',
                    created_by=user,
                )
                created_apps.append(app)
                log_action(user, 'created', 'Application', app.id, f"Applied candidate '{cand.candidate_name}' to job '{job.title}' via bulk-apply")
            except Exception as e:
                logger.exception(f"bulk_apply failed for candidate {cand.id}: {e}")
                errors.append({
                    "candidate_id": str(cand.id),
                    "candidate_name": cand.candidate_name,
                    "error": str(e),
                })

        if not created_apps:
            return Response({
                "error": "No new applications were created.",
                "skipped": skipped,
                "errors": errors,
            }, status=400)

        from candidates.tasks import simulate_bulk_resume_submission_notification
        simulate_bulk_resume_submission_notification([a.id for a in created_apps], action_user_id=user.id)

        tracker_data = self._build_tracker_preview_for_applications(created_apps, job)
        return Response({
            "message": f"Successfully applied {len(created_apps)} candidate(s) to '{job.title}'.",
            "created_count": len(created_apps),
            "application_ids": [str(a.id) for a in created_apps],
            "applications": ApplicationDetailSerializer(created_apps, many=True, context={'request': request}).data,
            **tracker_data,
            "skipped": skipped,
            "errors": errors,
        }, status=201)

    @action(detail=False, methods=['post'], url_path='bulk-add-and-apply', parser_classes=[MultiPartParser, FormParser])
    def bulk_add_and_apply(self, request):
        """
        Flow 2: Direct multiple resume upload for a job.
        Parses each resume, creates Candidate + Application (entering the standard approve/reject queue),
        and immediately returns the job's tracker format + editable tracker rows.
        """
        import uuid
        from pathlib import Path
        from .utils import parse_resume_task, _find_existing_candidate

        job_id = request.data.get('job_id')
        if not job_id:
            return Response({"error": "job_id is required."}, status=400)
        try:
            job_uuid = str(uuid.UUID(str(job_id)))
        except (ValueError, TypeError, AttributeError):
            return Response({"error": "job_id is not a valid UUID."}, status=400)

        resume_files = request.FILES.getlist('resumes') or request.FILES.getlist('resume')
        if not resume_files:
            return Response({"error": "Provide at least one resume file in 'resumes' (or 'resume')."}, status=400)

        user = request.user
        organization = user.organization

        job = Job.objects.select_related('client').filter(
            id=job_uuid, organization=organization, is_deleted=False
        ).first()
        if not job:
            return Response({"error": "Job not found."}, status=404)

        stage_id = request.data.get('current_stage_id')
        stage = None
        if stage_id:
            stage = Stage.objects.filter(id=stage_id, job=job).first()
        if not stage:
            stage = job.stages.order_by('order').first()

        synopsis = request.data.get('synopsis', '')
        current_ctc = request.data.get('current_ctc', '')
        expected_ctc = request.data.get('expected_ctc', '')
        notice_period = request.data.get('notice_period', '')

        allowed_exts = {'.pdf', '.doc', '.docx'}
        created_apps = []
        errors = []

        for resume_file in resume_files:
            filename = getattr(resume_file, 'name', 'unnamed')
            ext = Path(filename).suffix.lower()
            if ext not in allowed_exts:
                errors.append({"file": filename, "error": f"Unsupported file type '{ext}'. Allowed: PDF, DOC, DOCX."})
                continue

            try:
                parsed_data = {}
                try:
                    parsed_data = parse_resume_task(resume_file, organization=organization)
                    if not isinstance(parsed_data, dict) or "error" in parsed_data:
                        parsed_data = {}
                except Exception:
                    parsed_data = {}

                candidate_name = (
                    parsed_data.get("candidate_name")
                    or parsed_data.get("name")
                    or parsed_data.get("profile_name")
                    or Path(filename).stem
                )
                email = (parsed_data.get("email") or "").strip().lower()
                contact = parsed_data.get("contact") or parsed_data.get("phone_number") or parsed_data.get("phone") or ""
                current_profile = parsed_data.get("current_profile") or parsed_data.get("title") or "Not provided"
                current_company = parsed_data.get("current_company") or parsed_data.get("current_employer") or "Not provided"
                current_location = parsed_data.get("current_location") or parsed_data.get("location") or "Not specified"
                experience = parsed_data.get("experience") or "0 years"
                education = parsed_data.get("education") if isinstance(parsed_data.get("education"), (list, dict)) else []
                skills = parsed_data.get("skills") or []

                try:
                    resume_file.seek(0)
                except (AttributeError, OSError):
                    pass

                existing = _find_existing_candidate(email=email, phone=contact, organization=organization)
                is_duplicate = bool(existing)
                duplicate_of = existing if is_duplicate else None

                candidate = Candidate.objects.create(
                    candidate_name=candidate_name,
                    profile_name=candidate_name,
                    email=email,
                    contact=contact,
                    current_profile=current_profile,
                    current_company=current_company,
                    current_location=current_location,
                    experience=experience,
                    education=education,
                    skills=skills,
                    resume=resume_file,
                    resume_file_name=filename,
                    organization=organization,
                    uploaded_by=user,
                    is_duplicate=is_duplicate,
                    duplicate_of=duplicate_of,
                )

                app = Application.objects.create(
                    candidate=candidate,
                    job=job,
                    organization=organization,
                    current_stage=stage,
                    synopsis=synopsis,
                    current_ctc=current_ctc,
                    expected_ctc=expected_ctc,
                    notice_period=notice_period,
                    created_by=user,
                )
                created_apps.append(app)
                log_action(user, 'created', 'Candidate', candidate.id, "Created candidate via bulk-add-and-apply")
                log_action(user, 'created', 'Application', app.id, f"Applied candidate '{candidate.candidate_name}' to job '{job.title}' via bulk-add-and-apply")
            except Exception as e:
                logger.exception(f"bulk_add_and_apply failed for file {filename}: {e}")
                errors.append({"file": filename, "error": str(e)})

        if not created_apps:
            return Response({
                "error": "No resumes were uploaded successfully.",
                "errors": errors,
            }, status=400)

        from candidates.tasks import simulate_bulk_resume_submission_notification
        simulate_bulk_resume_submission_notification([a.id for a in created_apps], action_user_id=user.id)

        tracker_data = self._build_tracker_preview_for_applications(created_apps, job)
        return Response({
            "message": f"Successfully uploaded and applied {len(created_apps)} candidate(s) to '{job.title}'.",
            "created_count": len(created_apps),
            "application_ids": [str(a.id) for a in created_apps],
            "applications": ApplicationDetailSerializer(created_apps, many=True, context={'request': request}).data,
            **tracker_data,
            "errors": errors,
        }, status=201)

    @action(detail=True, methods=['post'], url_path='mark-duplicate')
    def mark_duplicate(self, request, pk=None):
        """
        Mark this candidate as a duplicate of another.
        POST body: { "duplicate_of": "<candidate_uuid>" }
        """
        candidate = self.get_object()
        dup_of_id = request.data.get('duplicate_of')
        if not dup_of_id:
            raise ValidationError({"error": "'duplicate_of' candidate ID is required."})
        try:
            canonical = Candidate.objects.get(
                id=dup_of_id,
                organization=request.user.organization,
                is_deleted=False
            )
        except Candidate.DoesNotExist:
            raise ValidationError({"error": "Canonical candidate not found."})
        if canonical.pk == candidate.pk:
            raise ValidationError({"error": "A candidate cannot be a duplicate of itself."})

        candidate.is_duplicate = True
        candidate.duplicate_of = canonical
        candidate.save(update_fields=['is_duplicate', 'duplicate_of', 'updated_at'])
        log_action(
            request.user, 'updated', 'Candidate', candidate.id,
            f"Marked '{candidate.candidate_name}' as duplicate of '{canonical.candidate_name}'"
        )
        return Response({
            "message": f"Candidate marked as duplicate of '{canonical.candidate_name}'.",
            "candidate": CandidateDetailSerializer(candidate).data,
        })

    @action(detail=True, methods=['post'], url_path='unmark-duplicate')
    def unmark_duplicate(self, request, pk=None):
        """Remove the duplicate flag from this candidate."""
        candidate = self.get_object()
        candidate.is_duplicate = False
        candidate.duplicate_of = None
        candidate.save(update_fields=['is_duplicate', 'duplicate_of', 'updated_at'])
        log_action(
            request.user, 'updated', 'Candidate', candidate.id,
            f"Removed duplicate flag from '{candidate.candidate_name}'"
        )
        return Response({"message": "Duplicate flag removed.", "candidate": CandidateDetailSerializer(candidate).data})


class ApplicationViewSet(viewsets.ModelViewSet):
    filter_backends  = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_class  = ApplicationFilterSet
    search_fields    = ['candidate__candidate_name', 'candidate__email', 'job__title']
    ordering_fields  = ['created_at', 'share_date', 'status']
    ordering         = ['-created_at']

    def get_serializer_class(self):
        if self.action == 'list':
            return ApplicationListSerializer
        return ApplicationDetailSerializer

    def get_permissions(self):
        """
        RBAC via common.permissions. All roles (incl. recruiters) can manage their assigned applications.
        Destroy restricted to admin. Uses IsAdminOrManager for safety on bulk-like actions.
        """
        if self.action in ['list', 'retrieve', 'create', 'update', 'partial_update',
                           'move_stage', 'bulk_move_stage', 'schedule_interview', 'send_to_client',
                           'preview_client_submission', 'preview_internal_submission',
                           'submit_for_review', 'review', 'bulk_review', 'grouped_approval_queue',
                           'approval_queue_list', 'manager_reminder', 'send_interview_to_client', 'update_interview_attendance']:
            return [permissions.IsAuthenticated()]
        if self.action == 'destroy':
            return [IsAdmin()]
        return [IsAdminOrManager()]

    def _check_job_manager_permission(self, request, job):
        user = request.user
        if user.role == UserRole.ADMIN:
            return True
        if user.role == UserRole.MANAGER:
            if job.hiring_manager == user or job.created_by == user:
                return True
        raise ValidationError({
            "error": "Permission Denied",
            "detail": "Only the admin or the manager who created/manages this job can perform this action."
        })

    def get_queryset(self):
        user = self.request.user
        qs = Application.objects.filter(is_deleted=False, organization=user.organization)
        if user.role in [UserRole.ADMIN, UserRole.MANAGER, UserRole.RECRUITER]:
            return qs
        return qs.none()

    def create(self, request, *args, **kwargs):
        from rest_framework import status
        is_many = isinstance(request.data, list)
        has_candidate_ids = isinstance(request.data, dict) and 'candidate_ids' in request.data
        
        if is_many or has_candidate_ids:
            created_apps = []
            
            # Normalize the payload into a list of single-submission dicts
            items = request.data if is_many else []
            if has_candidate_ids:
                job_id = request.data.get('job_id')
                # Optional fields that might be passed at the top level
                extra_data = {k: v for k, v in request.data.items() if k not in ['job_id', 'candidate_ids', 'candidate_id']}
                for cid in request.data.get('candidate_ids', []):
                    item = {"job_id": job_id, "candidate_id": cid}
                    item.update(extra_data)
                    items.append(item)
                    
            for item in items:
                serializer = self.get_serializer(data=item)
                serializer.is_valid(raise_exception=True)
                self.perform_create(serializer)
                created_apps.append(serializer.instance)
                
            job_title = created_apps[0].job.title if created_apps else "the job"
            return Response({
                "message": f"{len(created_apps)} candidates have been successfully submitted to {job_title}.",
                "data": self.get_serializer(created_apps, many=True).data
            }, status=status.HTTP_201_CREATED)
        else:
            serializer = self.get_serializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            self.perform_create(serializer)
            
            application = serializer.instance
            candidate = application.candidate
            job = application.job
            
            return Response({
                "message": f"{candidate.candidate_name} has been successfully submitted to {job.title}.",
                "data": self.get_serializer(application).data
            }, status=status.HTTP_201_CREATED)

    def perform_create(self, serializer):
        # We fetch candidate to inherit default values
        candidate = serializer.validated_data.get('candidate')
        
        # Pull defaults from candidate if not provided in the payload
        defaults = {}
        if candidate:
            if 'current_ctc' not in serializer.validated_data: defaults['current_ctc'] = candidate.current_ctc
            if 'expected_ctc' not in serializer.validated_data: defaults['expected_ctc'] = candidate.expected_ctc
            if 'notice_period' not in serializer.validated_data: defaults['notice_period'] = candidate.notice_period

        application = serializer.save(
            organization=self.request.user.organization,
            created_by=self.request.user,
            **defaults
        )
        log_action(
            self.request.user,
            'created',
            'Application',
            application.id,
            f"Assigned candidate '{application.candidate.candidate_name}' to job '{application.job.title}'"
        )
        
        # Save submission to history
        ApplicationHistory.objects.create(
            application=application,
            user=self.request.user,
            action="submitted",
            notes=f"Assigned candidate to job '{application.job.title}'",
            organization=application.organization
        )

        if not application.current_stage:
            first_stage = application.job.stages.filter(
                is_deleted=False
            ).order_by('order').first()
            if first_stage:
                application.current_stage = first_stage
                application.save()

        # Trigger notification to recruiters and the manager that a candidate was added to the job
        simulate_resume_submission_notification(application.id)

    def perform_update(self, serializer):
        # Capture old status before saving
        old_status = self.get_object().status
        application = serializer.save()
        
        # Check if status changed
        if old_status != application.status:
            if self.request.user.role in [UserRole.MANAGER, UserRole.ADMIN]:
                try:
                    frontend_base = getattr(settings, 'FRONTEND_URL', getattr(settings, 'FRONTEND_BASE_URL', 'https://recruitos.jmstech.co'))
                    url = f"{frontend_base}/positions/{application.job.id}/pipeline"
                    
                    uploader = application.created_by or application.candidate.uploaded_by
                    if uploader and uploader.organization_id == application.organization_id and uploader.email:
                        context = {
                            "recruiter_name": uploader.name,
                            "candidate_name": application.candidate.candidate_name,
                            "job_title": application.job.title,
                            "status": application.status,
                            "url": url,
                            "org_name": application.organization.name if application.organization else "RecruitOS",
                            "plain_message": f"The stage/status of {application.candidate.candidate_name} for {application.job.title} has been updated.\nPlease review the latest status and take the necessary action."
                        }
                        
                        send_org_email(
                            organization=application.organization,
                            subject=f"Stage Update: {application.candidate.candidate_name} — {application.job.title}",
                            template_name="generic_email",
                            context=context,
                            recipient_list=[uploader.email],
                            from_email_override=self.request.user.email
                        )
                except Exception as e:
                    logger.error(f"Failed to notify recruiters of status change: {e}")
                    
            elif self.request.user.role == UserRole.RECRUITER:
                try:
                    send_candidate_status_update_email(
                        application,
                        action=f"Stage moved to {application.status.replace('-', ' ').title()}",
                        notes="",
                        recruiter=self.request.user
                    )
                except Exception as e:
                    logger.error(f"Failed to send status update email: {e}")

        log_action(self.request.user, 'updated', 'Application', application.id, f"Updated application for {application.candidate.candidate_name}")

    def perform_destroy(self, instance):
        instance.is_deleted = True
        instance.deleted_at = timezone.now()
        instance.save()
        log_action(self.request.user, 'deleted', 'Application', instance.id, f"Deleted application for {instance.candidate.candidate_name}")

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop('partial', False)
        instance = self.get_object()
        
        # Prevent non-admin/manager from changing pipeline stage
        if 'current_stage_id' in request.data:
            if request.user.role not in [UserRole.ADMIN, UserRole.MANAGER]:
                if str(instance.current_stage_id) != str(request.data.get('current_stage_id')):
                    return Response({"error": "Only Admins and Managers can change the pipeline stage."}, status=403)
                    
        # The frontend pipeline board groups by `status`. We must prevent recruiters from changing it.
        if 'status' in request.data:
            if request.user.role not in [UserRole.ADMIN, UserRole.MANAGER]:
                if str(instance.status) != str(request.data.get('status')):
                    return Response({"error": "Only Admins and Managers can change the pipeline stage (status)."}, status=403)
        
        # If candidate data is provided, manually update the Candidate model
        # since it's marked as read_only in the ApplicationDetailSerializer.
        candidate_data = request.data.get('candidate')
        if candidate_data and isinstance(candidate_data, dict):
            from candidates.serializers import CandidateDetailSerializer
            candidate_serializer = CandidateDetailSerializer(instance.candidate, data=candidate_data, partial=True)
            if candidate_serializer.is_valid():
                candidate_serializer.save()
            else:
                return Response({"candidate_errors": candidate_serializer.errors}, status=400)
                
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        
        if serializer.is_valid():
            self.perform_update(serializer)
            return Response(serializer.data)
            
        return Response(serializer.errors, status=400)

    @action(detail=True, methods=['post'], url_path='move-stage')
    def move_stage(self, request, pk=None):
        if request.user.role not in [UserRole.ADMIN, UserRole.MANAGER, UserRole.RECRUITER]:
            return Response({"error": "Only Admins, Managers and Recruiters can change the pipeline stage."}, status=403)
            
        application = self.get_object()
        stage_id = request.data.get('stage_id')
        if not stage_id:
            return Response({"error": "stage_id is required."}, status=400)

        notes = request.data.get('notes')
        if notes is not None and not isinstance(notes, str):
            return Response({"error": "notes must be a string."}, status=400)
        notes = (notes or '').strip()

        try:
            stage = Stage.objects.get(id=stage_id, job=application.job)
            application.current_stage = stage
            if stage.name.lower() in ["hired", "joined"]:
                application.status = CandidateStatus.JOINED.value
            if notes:
                application.feedback = notes
            application.save()

            audit_detail = f"Stage moved to {stage.name}" + (f" | Notes: {notes}" if notes else "")
            log_action(request.user, 'updated', 'Application', application.id, audit_detail)
            
            # Save stage moved to history
            history_notes = f"Moved candidate to stage '{stage.name}'" + (f" — Notes: {notes}" if notes else "")
            ApplicationHistory.objects.create(
                application=application,
                user=request.user,
                action="stage_moved",
                notes=history_notes,
                organization=application.organization
            )

            if request.user.role == UserRole.RECRUITER:
                try:
                    frontend_base = getattr(settings, 'FRONTEND_URL', getattr(settings, 'FRONTEND_BASE_URL', 'https://recruitos.jmstech.co'))
                    url = f"{frontend_base}/positions/{application.job.id}/pipeline"
                    
                    manager = application.job.hiring_manager or application.job.created_by
                    if manager and manager.email:
                        notes_line = f"\nNotes: {notes}" if notes else ""
                        context = {
                            "manager_name": manager.name,
                            "candidate_name": application.candidate.candidate_name,
                            "job_title": application.job.title,
                            "status": stage.name,
                            "url": url,
                            "org_name": application.organization.name if application.organization else "RecruitOS",
                            "plain_message": f"The stage/status of {application.candidate.candidate_name} for {application.job.title} has been updated to {stage.name} by recruiter {request.user.name}.{notes_line}\nPlease review the latest status and take the necessary action."
                        }
                        
                        send_org_email(
                            organization=application.organization,
                            subject=f"Stage Update: {application.candidate.candidate_name} — {application.job.title}",
                            template_name="generic_email",
                            context=context,
                            recipient_list=[manager.email],
                            from_email_override=request.user.email
                        )
                except Exception as e:
                    logger.error(f"Failed to notify manager of stage change: {e}")
            elif request.user.role in [UserRole.MANAGER, UserRole.ADMIN]:
                try:
                    frontend_base = getattr(settings, 'FRONTEND_URL', getattr(settings, 'FRONTEND_BASE_URL', 'https://recruitos.jmstech.co'))
                    url = f"{frontend_base}/positions/{application.job.id}/pipeline"
                    
                    uploader = application.created_by or application.candidate.uploaded_by
                    if uploader and uploader.organization_id == application.organization_id and uploader.email:
                        context = {
                            "recruiter_name": uploader.name,
                            "candidate_name": application.candidate.candidate_name,
                            "job_title": application.job.title,
                            "status": stage.name,
                            "url": url,
                            "org_name": application.organization.name if application.organization else "RecruitOS",
                            "plain_message": f"The stage/status of {application.candidate.candidate_name} for {application.job.title} has been updated.\nPlease review the latest status and take the necessary action."
                        }
                        
                        send_org_email(
                            organization=application.organization,
                            subject=f"Stage Update: {application.candidate.candidate_name} — {application.job.title}",
                            template_name="generic_email",
                            context=context,
                            recipient_list=[uploader.email],
                            from_email_override=request.user.email
                        )
                except Exception as e:
                    logger.error(f"Failed to notify recruiters of stage change: {e}")

            if "interview" in stage.name.lower():
                from notifications.services import NotificationService
                uploader = application.created_by or application.candidate.uploaded_by
                if uploader and uploader.organization_id == application.organization_id:
                    NotificationService.create_notification(
                        user=uploader,
                        from_user=request.user,
                        organization=application.organization,
                        title="Candidate Moved to Interview Stage",
                        message=f"{application.candidate.candidate_name} has been moved to {stage.name}.",
                        type='info',
                        link=f"/positions/{application.job.id}/pipeline",
                        name=application.candidate.candidate_name,
                        event="Stage Update",
                        process="Pipeline"
                    )
                    # Also send email alert to the recruiter
                    try:
                        if uploader.email:
                            from accounts.email_utils import send_org_email
                            send_org_email(
                                organization=application.organization,
                                subject=f"Candidate Moved to Interview Stage: {application.candidate.candidate_name}",
                                template_name='generic_email',
                                context={
                                    'plain_message': f"{application.candidate.candidate_name} has been moved to the interview stage for {application.job.title}.\nPlease review the candidate details and proceed with the interview process."
                                },
                                recipient_list=[uploader.email],
                            )
                    except Exception as e:
                        logger.error(f"Failed to send interview stage alert email to recruiter: {e}")

            return Response(ApplicationDetailSerializer(application).data)
        except Stage.DoesNotExist:
            raise ValidationError({"error": "Invalid stage for this job", "detail": "Stage not found for this job"})

    @action(detail=False, methods=['post'], url_path='bulk-move-stage')
    def bulk_move_stage(self, request):
        """
        Move one or multiple applications (e.g., from 'Sent to Client' or any stage) to a target stage at once,
        with optional `notes`.
        """
        import uuid

        if request.user.role not in [UserRole.ADMIN, UserRole.MANAGER, UserRole.RECRUITER]:
            return Response(
                {"error": "Only Admins, Managers and Recruiters can change the pipeline stage."},
                status=403
            )

        application_ids = request.data.get('application_ids', [])
        stage_id = request.data.get('stage_id')
        notes = request.data.get('notes')

        if not isinstance(application_ids, list) or not application_ids:
            return Response({"error": "Provide a non-empty list of application_ids."}, status=400)

        if not stage_id:
            return Response({"error": "stage_id is required."}, status=400)

        if notes is not None and not isinstance(notes, str):
            return Response({"error": "notes must be a string."}, status=400)
        notes = (notes or '').strip()

        valid_app_uuids = []
        invalid_ids = []
        for raw_id in application_ids:
            try:
                valid_app_uuids.append(str(uuid.UUID(str(raw_id))))
            except (ValueError, TypeError, AttributeError):
                invalid_ids.append(raw_id)
        if invalid_ids:
            return Response(
                {"error": "One or more application_ids are not valid UUIDs.", "invalid_ids": invalid_ids},
                status=400
            )

        try:
            stage_uuid = str(uuid.UUID(str(stage_id)))
        except (ValueError, TypeError, AttributeError):
            return Response({"error": "stage_id is not a valid UUID."}, status=400)

        stage = Stage.objects.select_related('job', 'job__hiring_manager', 'job__created_by').filter(
            id=stage_uuid, job__organization=request.user.organization
        ).first()
        if not stage:
            return Response({"error": "Invalid stage."}, status=404)

        applications = list(
            self.get_queryset()
            .filter(id__in=valid_app_uuids)
            .select_related('candidate', 'job', 'organization')
        )
        if not applications:
            return Response({"error": "No valid applications found."}, status=404)

        updated_apps = []
        errors = []

        for app in applications:
            if app.job_id != stage.job_id:
                errors.append(f"{app.candidate.candidate_name}: Stage '{stage.name}' does not belong to job '{app.job.title}'.")
                continue

            app.current_stage = stage
            if stage.name.lower() in ["hired", "joined"]:
                app.status = CandidateStatus.JOINED.value
            if notes:
                app.feedback = notes
            app.save()

            audit_detail = f"Stage moved to {stage.name} (bulk)" + (f" | Notes: {notes}" if notes else "")
            log_action(request.user, 'updated', 'Application', app.id, audit_detail)

            history_notes = f"Moved candidate to stage '{stage.name}'" + (f" — Notes: {notes}" if notes else "")
            ApplicationHistory.objects.create(
                application=app,
                user=request.user,
                action="stage_moved",
                notes=history_notes,
                organization=app.organization
            )
            updated_apps.append(app)

        if not updated_apps:
            return Response(
                {"error": "No applications were moved.", "errors": errors},
                status=400
            )

        # Send one consolidated notification email to manager if moved by a recruiter
        if request.user.role == UserRole.RECRUITER:
            try:
                job = stage.job
                manager = job.hiring_manager or job.created_by
                if manager and manager.email:
                    frontend_base = getattr(settings, 'FRONTEND_URL', getattr(settings, 'FRONTEND_BASE_URL', 'https://recruitos.jmstech.co'))
                    url = f"{frontend_base}/positions/{job.id}/pipeline"
                    names = ", ".join(a.candidate.candidate_name for a in updated_apps)
                    notes_line = f"\nNotes: {notes}" if notes else ""
                    context = {
                        "manager_name": manager.name,
                        "candidate_name": names,
                        "job_title": job.title,
                        "status": stage.name,
                        "url": url,
                        "org_name": updated_apps[0].organization.name if updated_apps[0].organization else "RecruitOS",
                        "plain_message": (
                            f"The stage/status of {len(updated_apps)} candidate(s) ({names}) for {job.title} "
                            f"has been updated to {stage.name} by recruiter {request.user.name}.{notes_line}\n"
                            f"Please review the latest status and take the necessary action."
                        ),
                    }
                    send_org_email(
                        organization=updated_apps[0].organization,
                        subject=f"Stage Update: {len(updated_apps)} candidate(s) — {job.title}",
                        template_name="generic_email",
                        context=context,
                        recipient_list=[manager.email],
                        from_email_override=request.user.email,
                    )
            except Exception as e:
                logger.error(f"Failed to send bulk stage move email to manager: {e}")

        return Response({
            "message": f"Successfully moved {len(updated_apps)} application(s) to '{stage.name}'.",
            "updated_count": len(updated_apps),
            "stage": stage.name,
            "notes": notes,
            "application_ids": [str(a.id) for a in updated_apps],
            "errors": errors,
        }, status=200)



    @action(detail=False, methods=['post'], url_path='send-to-client')
    def send_to_client(self, request):
        """Bulk send applications to client."""
        application_ids = request.data.get('application_ids', [])
        
        if not isinstance(application_ids, list) or not application_ids:
            raise ValidationError({"error": "Provide a list of application_ids"})

        header_color = request.data.get('header_color')
        text_color = request.data.get('text_color')
        
        cc_emails_raw = request.data.get('cc_emails', [])
        if isinstance(cc_emails_raw, str):
            cc_emails = [e.strip() for e in cc_emails_raw.split(',') if e.strip()]
        elif isinstance(cc_emails_raw, list):
            cc_emails = [str(e).strip() for e in cc_emails_raw if str(e).strip()]
        else:
            cc_emails = []

        to_emails_raw = request.data.get('to_emails', [])
        if isinstance(to_emails_raw, str):
            to_emails = [e.strip() for e in to_emails_raw.split(',') if e.strip()]
        elif isinstance(to_emails_raw, list):
            to_emails = [str(e).strip() for e in to_emails_raw if str(e).strip()]
        else:
            return Response({"error": "to_emails must be a list of emails or a comma-separated string."}, status=400)

        subject_override = request.data.get('subject_override')
        text_override = request.data.get('text_override')

        applications = self.get_queryset().filter(id__in=application_ids).select_related('job', 'candidate', 'job__client')
        
        for app in applications:
            self._check_job_manager_permission(request, app.job)
        updated_count = 0
        errors = []

        from django.utils import timezone
        from datetime import timedelta
        three_months_ago = timezone.now() - timedelta(days=90)
        
        valid_applications_by_client = {}

        for application in applications:
            if application.job.hiring_for != 'client':
                errors.append(f"{application.candidate.candidate_name}: Job is not hiring for a client")
                continue
                
            if request.user.role == 'recruiter':
                duplicate_client_sub = ClientSubmission.objects.filter(
                    application__candidate=application.candidate,
                    application__job__client=application.job.client,
                    sent_at__gte=three_months_ago
                )
                if duplicate_client_sub.exists():
                    errors.append(f"{application.candidate.candidate_name}: Profile already shared to this client in last 3 months.")
                    continue

            if hasattr(application, 'client_submission'):
                errors.append(f"{application.candidate.candidate_name}: Submission already exists")
                continue

            client = application.job.client
            client_email = client.email if client else None
            recipient_name = client.company_name if client else "client"
            
            if client and application.job.team_member_id:
                found_tm = False
                tm_email = None
                if isinstance(client.team_members, list):
                    for tm in client.team_members:
                        if isinstance(tm, dict) and str(tm.get('id')) == str(application.job.team_member_id):
                            found_tm = True
                            tm_email = tm.get('email')
                            if tm.get('name'):
                                recipient_name = tm.get('name')
                            break
                if not found_tm:
                    errors.append(f"{application.candidate.candidate_name}: Assigned team member not found in client.")
                    continue
                if not tm_email:
                    errors.append(f"{application.candidate.candidate_name}: Assigned team member does not have a valid email.")
                    continue
                client_email = tm_email
                
            if not client_email:
                errors.append(f"{application.candidate.candidate_name}: Client does not have a valid email.")
                continue

            submission = ClientSubmission.objects.create(
                application=application,
                sent_by=request.user,
                status=SubmissionStatus.PENDING,
                organization=request.user.organization
            )
            
            old_review_status = application.manager_review_status
            application.manager_review_status = ManagerReviewStatus.ACCEPTED.value
            if not application.manager_review_notes:
                application.manager_review_notes = "Auto-approved while sending to client"

            application.status = CandidateStatus.SENT_TO_CLIENT.value
            application.save()
            
            if old_review_status != ManagerReviewStatus.ACCEPTED.value:
                log_action(
                    request.user, 'reviewed', 'Application', application.id,
                    "Manager auto-approved application before sending to client"
                )
                ApplicationHistory.objects.create(
                    application=application,
                    user=request.user,
                    action=ManagerReviewStatus.ACCEPTED.value,
                    notes="Auto-approved while sending to client",
                    organization=application.organization
                )
            
            log_action(request.user, 'sent', 'Application', application.id, f"Sent {application.candidate.candidate_name} to client")

            ApplicationHistory.objects.create(
                application=application,
                user=request.user,
                action="sent_to_client",
                notes=f"Shared candidate profile with client: {recipient_name}",
                organization=application.organization
            )

            group_key = (application.job.id, client_email, recipient_name)
            if group_key not in valid_applications_by_client:
                valid_applications_by_client[group_key] = []
            valid_applications_by_client[group_key].append(application.id)
            
            updated_count += 1

        if valid_applications_by_client:
            from candidates.tasks import simulate_bulk_client_submission_email
            from clients.models import TeamMemberTrackerFormat
            from candidates.models import Job

            for (job_id, client_email, recipient_name), app_ids in valid_applications_by_client.items():
                final_header = header_color
                final_text = text_color

                if not (final_header and final_text):
                    job = Job.objects.filter(id=job_id).select_related('client').first()
                    if job and job.client:
                        tf = TeamMemberTrackerFormat.objects.filter(
                            client=job.client,
                            team_member_id=str(job.team_member_id) if job.team_member_id else ""
                        ).first()
                        if tf:
                            if not final_header: final_header = tf.header_color
                            if not final_text: final_text = tf.text_color

                simulate_bulk_client_submission_email(
                    app_ids, client_email, recipient_name, final_header, final_text, 
                    cc_emails=cc_emails, subject_override=subject_override, text_override=text_override,
                    extra_to_emails=to_emails
                )

        return Response({
            "message": f"Successfully sent {updated_count} applications to client.",
            "errors": errors
        }, status=200)

    @action(detail=False, methods=['post'], url_path='preview-client-submission')
    def preview_client_submission(self, request):
        """
        Preview the exact bulk client submission tracker email without sending it.
        Matches the exact template, branding, tracker columns, and colors used in `send_to_client`.
        """
        import uuid

        application_ids = request.data.get('application_ids', [])
        if not isinstance(application_ids, list) or not application_ids:
            return Response(
                {"error": "Provide a non-empty list of application_ids."},
                status=400
            )

        # Validate UUIDs upfront to prevent DB ValueError / 500
        valid_uuids = []
        invalid_ids = []
        for raw_id in application_ids:
            try:
                valid_uuids.append(str(uuid.UUID(str(raw_id))))
            except (ValueError, TypeError, AttributeError):
                invalid_ids.append(raw_id)

        if invalid_ids:
            return Response(
                {
                    "error": "One or more application_ids are not valid UUIDs.",
                    "invalid_ids": invalid_ids
                },
                status=400
            )

        header_color = request.data.get('header_color')
        text_color = request.data.get('text_color')
        subject_override = request.data.get('subject_override')
        text_override = request.data.get('text_override')

        cc_emails_raw = request.data.get('cc_emails', [])
        if isinstance(cc_emails_raw, str):
            cc_emails = [e.strip() for e in cc_emails_raw.split(',') if e.strip()]
        elif isinstance(cc_emails_raw, list):
            cc_emails = [str(e).strip() for e in cc_emails_raw if str(e).strip()]
        else:
            return Response(
                {"error": "cc_emails must be a list of emails or a comma-separated string."},
                status=400
            )

        to_emails_raw = request.data.get('to_emails', [])
        if isinstance(to_emails_raw, str):
            extra_to_emails = [e.strip() for e in to_emails_raw.split(',') if e.strip()]
        elif isinstance(to_emails_raw, list):
            extra_to_emails = [str(e).strip() for e in to_emails_raw if str(e).strip()]
        else:
            return Response(
                {"error": "to_emails must be a list of emails or a comma-separated string."},
                status=400
            )

        applications = list(
            self.get_queryset()
            .filter(id__in=valid_uuids)
            .select_related('job', 'candidate', 'job__client', 'organization')
        )
        if not applications:
            return Response(
                {"error": "No valid applications found for the provided application_ids."},
                status=404
            )

        warnings = []
        found_ids = {str(app.id) for app in applications}
        missing_ids = [uid for uid in valid_uuids if uid not in found_ids]
        if missing_ids:
            warnings.append(f"Some applications were not found or not accessible: {', '.join(missing_ids)}")

        first_app = applications[0]
        if not first_app.job:
            return Response(
                {"error": "The selected application is not linked to any job."},
                status=400
            )

        if first_app.job.hiring_for != 'client':
            return Response(
                {"error": "The selected job is not hiring for a client."},
                status=400
            )

        distinct_job_ids = {app.job_id for app in applications}
        if len(distinct_job_ids) > 1:
            warnings.append("Selected applications belong to multiple jobs; preview is rendered using the first job's client and tracker format.")

        client = first_app.job.client
        if not client:
            return Response(
                {"error": "The job associated with these applications does not have a client assigned."},
                status=400
            )

        client_email = client.email or ""
        recipient_name = client.company_name or "Client"

        if first_app.job.team_member_id and isinstance(client.team_members, list):
            found_tm = False
            for tm in client.team_members:
                if isinstance(tm, dict) and str(tm.get('id')) == str(first_app.job.team_member_id):
                    found_tm = True
                    if tm.get('email'):
                        client_email = tm.get('email')
                    else:
                        warnings.append("Assigned team member does not have an email configured; falling back to client email.")
                    if tm.get('name'):
                        recipient_name = tm.get('name')
                    break
            if not found_tm:
                warnings.append("Assigned team member was not found on the client; falling back to client email.")

        if not client_email:
            warnings.append("Client does not have a valid email configured.")

        from candidates.tasks import simulate_bulk_client_submission_email
        from clients.models import TeamMemberTrackerFormat

        final_header = header_color
        final_text = text_color
        if not (final_header and final_text):
            tf = TeamMemberTrackerFormat.objects.filter(
                client=client,
                team_member_id=str(first_app.job.team_member_id) if first_app.job.team_member_id else "",
                is_deleted=False
            ).first()
            if tf:
                if not final_header:
                    final_header = tf.header_color
                if not final_text:
                    final_text = tf.text_color

        try:
            preview_result = simulate_bulk_client_submission_email(
                [app.id for app in applications],
                client_email or "client@example.com",
                recipient_name,
                final_header,
                final_text,
                cc_emails=cc_emails,
                subject_override=subject_override,
                text_override=text_override,
                preview_only=True,
                extra_to_emails=extra_to_emails
            )

            if not preview_result:
                return Response(
                    {"error": "Failed to generate preview. No email content was produced."},
                    status=400
                )

            final_to_emails = []
            seen_to = set()
            for raw_e in ([client_email] if client_email else []) + extra_to_emails:
                e = str(raw_e).strip()
                if e and e.lower() not in seen_to:
                    seen_to.add(e.lower())
                    final_to_emails.append(e)

            subject, html_message, plain_message = preview_result
            return Response({
                "subject": subject,
                "html_message": html_message,
                "plain_message": plain_message,
                "to": client_email,
                "to_emails": final_to_emails,
                "recipient_name": recipient_name,
                "cc_emails": cc_emails,
                "header_color": final_header,
                "text_color": final_text,
                "application_count": len(applications),
                "warnings": warnings,
            }, status=200)
        except Exception as e:
            logger.exception(f"Failed to generate client submission preview: {e}")
            return Response(
                {"error": f"Failed to generate preview: {str(e)}"},
                status=500
            )

    @action(detail=False, methods=['post'], url_path='preview-internal-submission')
    def preview_internal_submission(self, request):
        """
        Preview the exact internal CV upload / tracker email (resume_submission.html) without sending it.
        Matches the exact template, tracker fields, colors, and org branding used in `simulate_resume_submission_notification`.
        """
        import uuid

        application_id = request.data.get('application_id')
        if not application_id:
            app_ids = request.data.get('application_ids', [])
            if isinstance(app_ids, list) and app_ids:
                application_id = app_ids[0]

        if not application_id:
            return Response(
                {"error": "Provide application_id (or a non-empty application_ids list)."},
                status=400
            )

        try:
            valid_uuid = str(uuid.UUID(str(application_id)))
        except (ValueError, TypeError, AttributeError):
            return Response(
                {"error": "application_id is not a valid UUID.", "invalid_id": application_id},
                status=400
            )

        application = (
            self.get_queryset()
            .filter(id=valid_uuid)
            .select_related('job', 'candidate', 'job__client', 'job__hiring_manager', 'job__created_by', 'organization')
            .first()
        )
        if not application:
            return Response(
                {"error": "Application not found or not accessible."},
                status=404
            )

        if not application.job:
            return Response(
                {"error": "The selected application is not linked to any job."},
                status=400
            )

        header_color = request.data.get('header_color')
        text_color = request.data.get('text_color')
        subject_override = request.data.get('subject_override')
        text_override = request.data.get('text_override')

        warnings = []
        manager = application.job.hiring_manager or application.job.created_by
        manager_email = manager.email if manager and manager.email else ""
        recipient_name = manager.name if manager and manager.name else "Manager"

        if not manager_email:
            warnings.append("No hiring manager or job creator email is configured for this job.")

        final_header = header_color
        final_text = text_color
        if not (final_header and final_text) and application.job.client:
            from clients.models import TeamMemberTrackerFormat
            tf = TeamMemberTrackerFormat.objects.filter(
                client=application.job.client,
                team_member_id=str(application.job.team_member_id) if application.job.team_member_id else "",
                is_deleted=False
            ).first()
            if tf:
                if not final_header:
                    final_header = tf.header_color
                if not final_text:
                    final_text = tf.text_color

        try:
            preview_result = simulate_resume_submission_notification(
                application.id,
                header_color=final_header,
                text_color=final_text,
                subject_override=subject_override,
                text_override=text_override,
                preview_only=True
            )

            if not preview_result:
                return Response(
                    {"error": "Failed to generate internal preview. No email content was produced."},
                    status=400
                )

            subject, html_message, plain_message = preview_result
            return Response({
                "subject": subject,
                "html_message": html_message,
                "plain_message": plain_message,
                "to": manager_email,
                "recipient_name": recipient_name,
                "header_color": final_header,
                "text_color": final_text,
                "warnings": warnings,
            }, status=200)
        except Exception as e:
            logger.exception(f"Failed to generate internal submission preview: {e}")
            return Response(
                {"error": f"Failed to generate internal preview: {str(e)}"},
                status=500
            )

    @action(detail=False, methods=['post'], url_path='resend-client')
    def resend_to_client(self, request):
        """Bulk resend applications to client without restriction."""
        application_ids = request.data.get('application_ids', [])
        
        if not isinstance(application_ids, list) or not application_ids:
            raise ValidationError({"error": "Provide a list of application_ids"})

        header_color = request.data.get('header_color')
        text_color = request.data.get('text_color')
        
        cc_emails_raw = request.data.get('cc_emails', [])
        if isinstance(cc_emails_raw, str):
            cc_emails = [e.strip() for e in cc_emails_raw.split(',') if e.strip()]
        elif isinstance(cc_emails_raw, list):
            cc_emails = [str(e).strip() for e in cc_emails_raw if str(e).strip()]
        else:
            cc_emails = []

        to_emails_raw = request.data.get('to_emails', [])
        if isinstance(to_emails_raw, str):
            to_emails = [e.strip() for e in to_emails_raw.split(',') if e.strip()]
        elif isinstance(to_emails_raw, list):
            to_emails = [str(e).strip() for e in to_emails_raw if str(e).strip()]
        else:
            return Response({"error": "to_emails must be a list of emails or a comma-separated string."}, status=400)

        subject_override = request.data.get('subject_override')
        text_override = request.data.get('text_override')

        applications = self.get_queryset().filter(id__in=application_ids).select_related('job', 'candidate', 'job__client')
        
        for app in applications:
            self._check_job_manager_permission(request, app.job)
        updated_count = 0
        errors = []
        
        valid_applications_by_client = {}

        for application in applications:
            if application.job.hiring_for != 'client':
                errors.append(f"{application.candidate.candidate_name}: Job is not hiring for a client")
                continue

            client = application.job.client
            client_email = client.email if client else None
            recipient_name = client.company_name if client else "client"
            
            if client and application.job.team_member_id:
                found_tm = False
                tm_email = None
                if isinstance(client.team_members, list):
                    for tm in client.team_members:
                        if isinstance(tm, dict) and str(tm.get('id')) == str(application.job.team_member_id):
                            found_tm = True
                            tm_email = tm.get('email')
                            if tm.get('name'):
                                recipient_name = tm.get('name')
                            break
                if not found_tm:
                    errors.append(f"{application.candidate.candidate_name}: Assigned team member not found in client.")
                    continue
                if not tm_email:
                    errors.append(f"{application.candidate.candidate_name}: Assigned team member does not have a valid email.")
                    continue
                client_email = tm_email
                
            if not client_email:
                errors.append(f"{application.candidate.candidate_name}: Client does not have a valid email.")
                continue

            # Instead of failing if submission exists, we ensure it exists
            if not hasattr(application, 'client_submission'):
                submission = ClientSubmission.objects.create(
                    application=application,
                    sent_by=request.user,
                    status=SubmissionStatus.PENDING,
                    organization=request.user.organization
                )
            else:
                submission = application.client_submission
                # Optionally update the user who sent it recently
                submission.sent_by = request.user
                submission.save(update_fields=['sent_by'])
            
            # Ensure status is SENT_TO_CLIENT
            if application.status != CandidateStatus.SENT_TO_CLIENT.value:
                old_review_status = application.manager_review_status
                application.manager_review_status = ManagerReviewStatus.ACCEPTED.value
                if not application.manager_review_notes:
                    application.manager_review_notes = "Auto-approved while resending to client"

                application.status = CandidateStatus.SENT_TO_CLIENT.value
                application.save()
                
                if old_review_status != ManagerReviewStatus.ACCEPTED.value:
                    log_action(
                        request.user, 'reviewed', 'Application', application.id,
                        "Manager auto-approved application before resending to client"
                    )
                    ApplicationHistory.objects.create(
                        application=application,
                        user=request.user,
                        action=ManagerReviewStatus.ACCEPTED.value,
                        notes="Auto-approved while resending to client",
                        organization=application.organization
                    )
            
            log_action(request.user, 'sent', 'Application', application.id, f"Resent {application.candidate.candidate_name} to client")

            ApplicationHistory.objects.create(
                application=application,
                user=request.user,
                action="resent_to_client",
                notes=f"Reshared candidate profile with client: {recipient_name}",
                organization=application.organization
            )

            group_key = (application.job.id, client_email, recipient_name)
            if group_key not in valid_applications_by_client:
                valid_applications_by_client[group_key] = []
            valid_applications_by_client[group_key].append(application.id)
            
            updated_count += 1

        if valid_applications_by_client:
            from candidates.tasks import simulate_bulk_client_submission_email
            from clients.models import TeamMemberTrackerFormat
            from candidates.models import Job

            for (job_id, client_email, recipient_name), app_ids in valid_applications_by_client.items():
                final_header = header_color
                final_text = text_color

                if not (final_header and final_text):
                    job = Job.objects.filter(id=job_id).select_related('client').first()
                    if job and job.client:
                        tf = TeamMemberTrackerFormat.objects.filter(
                            client=job.client,
                            team_member_id=str(job.team_member_id) if job.team_member_id else ""
                        ).first()
                        if tf:
                            if not final_header: final_header = tf.header_color
                            if not final_text: final_text = tf.text_color

                simulate_bulk_client_submission_email(
                    app_ids, 
                    client_email, 
                    recipient_name, 
                    final_header, 
                    final_text, 
                    cc_emails=cc_emails,
                    from_email_override=request.user.email,
                    subject_override=subject_override,
                    text_override=text_override,
                    extra_to_emails=to_emails
                )

        return Response({
            "message": f"Successfully resent {updated_count} applications to client.",
            "errors": errors
        }, status=200)

    @action(detail=False, methods=['post'], url_path='manager-reminder')
    def manager_reminder(self, request):
        """Bulk send reminder for applications to manager."""
        application_ids = request.data.get('application_ids', [])
        
        if not isinstance(application_ids, list) or not application_ids:
            raise ValidationError({"error": "Provide a list of application_ids"})

        applications = self.get_queryset().filter(id__in=application_ids).select_related('job', 'candidate')
        if not applications.exists():
            raise ValidationError({"error": "No valid applications found."})

        from candidates.models import ApplicationHistory
        for app in applications:
            manager = app.job.hiring_manager or app.job.created_by
            manager_name = manager.name if manager else "manager"
            
            log_action(request.user, 'sent', 'Application', app.id, f"Sent reminder to manager for {app.candidate.candidate_name}")
            
            ApplicationHistory.objects.create(
                application=app,
                user=request.user,
                action="manager_reminder",
                notes=f"Sent a review reminder to manager: {manager_name}",
                organization=app.organization
            )

        from candidates.tasks import simulate_manager_reminder_email
        simulate_manager_reminder_email(application_ids, action_user_id=request.user.id)

        return Response({
            "message": f"Successfully sent reminders for {applications.count()} applications to managers."
        }, status=200)

    @action(detail=False, methods=['post'], url_path='client-reminder')
    def client_reminder(self, request):
        """Bulk send reminder for applications to client."""
        application_ids = request.data.get('application_ids', [])
        
        if not isinstance(application_ids, list) or not application_ids:
            raise ValidationError({"error": "Provide a list of application_ids"})

        header_color = request.data.get('header_color')
        text_color = request.data.get('text_color')

        applications = self.get_queryset().filter(id__in=application_ids).select_related('job', 'candidate', 'job__client')
        updated_count = 0
        errors = []
        valid_applications_by_client = {}

        for application in applications:
            if application.job.hiring_for != 'client':
                errors.append(f"{application.candidate.candidate_name}: Job is not hiring for a client")
                continue

            client = application.job.client
            client_email = client.email if client else None
            recipient_name = client.company_name if client else "client"
            
            if client and application.job.team_member_id:
                found_tm = False
                tm_email = None
                if isinstance(client.team_members, list):
                    for tm in client.team_members:
                        if isinstance(tm, dict) and str(tm.get('id')) == str(application.job.team_member_id):
                            found_tm = True
                            tm_email = tm.get('email')
                            if tm.get('name'):
                                recipient_name = tm.get('name')
                            break
                if not found_tm:
                    errors.append(f"{application.candidate.candidate_name}: Assigned team member not found in client.")
                    continue
                if not tm_email:
                    errors.append(f"{application.candidate.candidate_name}: Assigned team member does not have a valid email.")
                    continue
                client_email = tm_email
                
            if not client_email:
                errors.append(f"{application.candidate.candidate_name}: Client does not have a valid email.")
                continue

            log_action(request.user, 'sent', 'Application', application.id, f"Sent reminder to client for {application.candidate.candidate_name}")
            
            ApplicationHistory.objects.create(
                application=application,
                user=request.user,
                action="client_reminder",
                notes=f"Sent a reminder to client: {recipient_name}",
                organization=application.organization
            )

            group_key = (application.job.id, client_email, recipient_name)
            if group_key not in valid_applications_by_client:
                valid_applications_by_client[group_key] = []
            valid_applications_by_client[group_key].append(application.id)
            
            updated_count += 1

        if valid_applications_by_client:
            from candidates.tasks import simulate_bulk_client_reminder_email
            from clients.models import TeamMemberTrackerFormat
            from candidates.models import Job

            for (job_id, client_email, recipient_name), app_ids in valid_applications_by_client.items():
                final_header = header_color
                final_text = text_color

                if not (final_header and final_text):
                    job = Job.objects.filter(id=job_id).select_related('client').first()
                    if job and job.client:
                        tf = TeamMemberTrackerFormat.objects.filter(
                            client=job.client,
                            team_member_id=str(job.team_member_id) if job.team_member_id else ""
                        ).first()
                        if tf:
                            if not final_header: final_header = tf.header_color
                            if not final_text: final_text = tf.text_color

                simulate_bulk_client_reminder_email(app_ids, client_email, recipient_name, final_header, final_text)

        return Response({
            "message": f"Successfully sent reminders for {updated_count} applications to client.",
            "errors": errors
        }, status=200)

    @action(detail=True, methods=['post'], url_path='schedule-interview')
    def schedule_interview(self, request, pk=None):
        application = self.get_object()
        
        # Check if a schedule already exists to allow for resubmissions
        existing_schedule = None
        if hasattr(application, 'interview_schedule'):
            existing_schedule = application.interview_schedule

        raw_note = request.data.get('notes', request.data.get('note'))
        if raw_note is not None and not isinstance(raw_note, str):
            return Response({"error": "notes must be a string."}, status=400)
        note_text = (raw_note or '').strip()
        prev_notes = (existing_schedule.notes or '').strip() if existing_schedule else ''

        serializer = InterviewScheduleSerializer(existing_schedule, data=request.data)
        if serializer.is_valid():
            schedule = serializer.save(
                application=application,
                organization=request.user.organization,
                manager_approval_status='pending', # Reset to pending on resubmit
                attendance_status='pending'        # Reset attendance status on resubmit
            )
            if existing_schedule and note_text:
                if prev_notes and prev_notes != note_text:
                    schedule.notes = f"{prev_notes}\n\n[Rescheduled]: {note_text}"
                else:
                    schedule.notes = note_text
                schedule.save(update_fields=['notes'])

            application.status = CandidateStatus.INTERVIEW_ALIGN.value
            application.save()

            action_verb = "Rescheduled" if existing_schedule else "Scheduled"
            audit_detail = f"{action_verb} interview for {application.candidate.candidate_name}" + (f" | Notes: {note_text}" if note_text else "")
            log_action(request.user, 'updated', 'Application', application.id, audit_detail)
            
            # Save interview scheduled to history
            history_verb = "Rescheduled" if existing_schedule else "Proposed"
            history_notes = f"{history_verb} {schedule.mode} interview on {schedule.date} at {schedule.time}. Pending manager approval."
            if note_text:
                history_notes += f" Notes: {note_text}"
            ApplicationHistory.objects.create(
                application=application,
                user=request.user,
                action="interview_scheduled",
                notes=history_notes,
                organization=application.organization
            )
            
            # Send approval request to manager instead of immediate reminder
            send_interview_approval_request_email(schedule.id, action_user_id=request.user.id)

            return Response(InterviewScheduleSerializer(schedule).data, status=201)
        return Response(serializer.errors, status=400)

    @action(detail=True, methods=['post'], url_path='approve-interview-schedule')
    def approve_interview_schedule(self, request, pk=None):
        application = self.get_object()
        self._check_job_manager_permission(request, application.job)
        status = request.data.get('status')
        if status not in ['approved', 'rejected']:
            raise ValidationError({"error": "Status must be 'approved' or 'rejected'"})

        raw_note = request.data.get('notes', request.data.get('note'))
        if raw_note is not None and not isinstance(raw_note, str):
            return Response({"error": "notes must be a string."}, status=400)
        note_text = (raw_note or '').strip()

        try:
            schedule = application.interview_schedule
            schedule.manager_approval_status = status
            if note_text:
                if schedule.notes:
                    schedule.notes = f"{schedule.notes}\n\n[Manager {status.title()}]: {note_text}"
                else:
                    schedule.notes = f"[Manager {status.title()}]: {note_text}"
            schedule.save()

            audit_detail = f"Manager {status} interview schedule for {application.candidate.candidate_name}" + (f" | Notes: {note_text}" if note_text else "")
            log_action(request.user, 'updated', 'InterviewSchedule', schedule.id, audit_detail)

            history_notes = f"Manager {status} the interview schedule."
            if note_text:
                history_notes += f" Notes: {note_text}"
            ApplicationHistory.objects.create(
                application=application,
                user=request.user,
                action=f"interview_{status}",
                notes=history_notes,
                organization=application.organization
            )
            send_interview_approval_result_email(schedule.id, action_user_id=request.user.id)
            if status == 'approved':
                simulate_interview_reminder(schedule.id, action_user_id=request.user.id)
            return Response({"message": f"Interview schedule {status}", "notes": note_text})
        except InterviewSchedule.DoesNotExist:
            raise ValidationError({"error": "No interview schedule found for this application"})

    @action(detail=False, methods=['post'], url_path='send-interview-to-client')
    def send_interview_to_client(self, request):
        application_ids = request.data.get('application_ids', [])
        
        if not isinstance(application_ids, list) or not application_ids:
            raise ValidationError({"error": "Provide a list of application_ids"})

        applications = self.get_queryset().filter(id__in=application_ids).select_related('job', 'candidate', 'job__client', 'interview_schedule')
        for app in applications:
            self._check_job_manager_permission(request, app.job)
        
        updated_count = 0
        errors = []
        valid_schedules_by_client = {}

        for application in applications:
            try:
                schedule = application.interview_schedule
            except Exception:
                errors.append(f"{application.candidate.candidate_name}: No interview schedule found")
                continue
            
            client_email = None
            recipient_name = "Client"

            if application.job.client:
                client_email = application.job.client.email
                recipient_name = application.job.client.company_name
                if application.job.team_member_id and isinstance(application.job.client.team_members, list):
                    for tm in application.job.client.team_members:
                        if isinstance(tm, dict) and str(tm.get('id')) == str(application.job.team_member_id) and tm.get('email'):
                            client_email = tm.get('email')
                            recipient_name = tm.get('name', recipient_name)
                            break
                            
            if client_email:
                group_key = (application.job.id, client_email, recipient_name)
                if group_key not in valid_schedules_by_client:
                    valid_schedules_by_client[group_key] = []
                valid_schedules_by_client[group_key].append(schedule.id)
                log_action(request.user, 'sent', 'InterviewSchedule', schedule.id, f"Sent interview details to client for {application.candidate.candidate_name}")
                updated_count += 1
            else:
                errors.append(f"{application.candidate.candidate_name}: Client email not found")

        if not valid_schedules_by_client and errors:
            return Response({"error": "Failed to send interviews", "details": errors}, status=400)

        if valid_schedules_by_client:
            from candidates.tasks import simulate_bulk_client_interview_details_email
            for (job_id, client_email, recipient_name), schedule_ids in valid_schedules_by_client.items():
                simulate_bulk_client_interview_details_email(schedule_ids, client_email, recipient_name, request.user.id)

        return Response({
            "message": f"Successfully sent {updated_count} interview schedules to client.",
            "errors": errors
        }, status=200)


    @action(detail=True, methods=['post'], url_path='update-interview-attendance')
    def update_interview_attendance(self, request, pk=None):
        application = self.get_object()
        status = request.data.get('status')
        notes = request.data.get('notes', '').strip()
        from candidates.models import InterviewAttendanceStatus
        if status not in InterviewAttendanceStatus.values:
            raise ValidationError({"error": f"Invalid attendance status. Must be one of: {InterviewAttendanceStatus.values}"})
        try:
            schedule = application.interview_schedule
            schedule.attendance_status = status
            
            if notes:
                if schedule.notes:
                    schedule.notes = f"{schedule.notes}\n\n[Attendance - {status.title()}]: {notes}"
                else:
                    schedule.notes = notes
            
            schedule.save()
            
            history_notes = f"Interview attendance updated to {status}."
            if notes:
                history_notes += f" Notes: {notes}"
                
            log_action(request.user, 'updated', 'InterviewSchedule', schedule.id, f"Updated attendance status to {status} for {application.candidate.candidate_name}")
            ApplicationHistory.objects.create(
                application=application,
                user=request.user,
                action="attendance_updated",
                notes=history_notes,
                organization=application.organization
            )
            send_attendance_update_email(schedule.id, action_user_id=request.user.id)
            return Response({"message": f"Attendance status updated to {status}"})
        except InterviewSchedule.DoesNotExist:
            raise ValidationError({"error": "No interview schedule found for this application"})

    @action(detail=True, methods=['post'], url_path='review')
    def review(self, request, pk=None):
        application = self.get_object()
        self._check_job_manager_permission(request, application.job)
        status = request.data.get('status')
        notes = request.data.get('notes', '')

        if status not in ManagerReviewStatus.values:
            raise ValidationError({
                "error": "Invalid review status",
                "detail": f"Status must be one of: {ManagerReviewStatus.values}"
            })

        old_status = application.manager_review_status

        # Save review details
        application.manager_review_status = status
        application.manager_review_notes = notes

        # Map rejection to overall application status
        if status == ManagerReviewStatus.REJECTED:
            application.status = CandidateStatus.REJECTED.value

        application.save()

        if old_status != status:
            log_action(
                request.user, 'reviewed', 'Application', application.id,
                f"Manager review action: {status} with notes: '{notes[:60]}'"
            )

            # Save manager review action to history
            ApplicationHistory.objects.create(
                application=application,
                user=request.user,
                action=status,
                notes=notes,
                organization=application.organization
            )

            # Trigger email notification to recruiter
            try:
                send_manager_review_email(application, from_email=request.user.email)
            except Exception as e:
                print(f"Failed to send manager review email: {e}")

        # Automatically send to client if approved
        if status == ManagerReviewStatus.ACCEPTED:
            try:
                if isinstance(request.data, dict):
                    request.data['application_ids'] = [str(application.id)]
                elif hasattr(request.data, '_mutable'):
                    was_mutable = request.data._mutable
                    request.data._mutable = True
                    request.data.setlist('application_ids', [str(application.id)])
                    request.data._mutable = was_mutable
                self.send_to_client(request)
            except Exception as e:
                print(f"Auto-send to client failed: {e}")

        return Response(ApplicationDetailSerializer(application).data)

    @action(detail=False, methods=['get'], url_path='approval-queue-list')
    def approval_queue_list(self, request):
        """
        API to get a list of applications filtered by a specific approval status.
        Query params:
        - job_id: UUID
        - approval_status: 'pending', 'approved', or 'rejected'
        - stage: string (optional, to filter for a specific stage name)
        """
        job_id = request.query_params.get('job_id')
        approval_status = request.query_params.get('approval_status')
        stage_name = request.query_params.get('stage') or request.query_params.get('stage_name')
        
        queryset = self.filter_queryset(self.get_queryset())
        
        # Exclude deleted jobs to match dashboard counts
        queryset = queryset.filter(job__is_deleted=False)
        
        # Apply role-based job visibility (like dashboard)
        user = request.user
        from accounts.models import UserRole
        if user.role == UserRole.MANAGER:
            queryset = queryset.filter(job__created_by=user)
        elif user.role == UserRole.RECRUITER:
            queryset = queryset.filter(job__assigned_recruiters=user)
        
        from django.db.models import Q
        if job_id:
            queryset = queryset.filter(job_id=job_id)
            
        if approval_status == 'pending':
            queryset = queryset.filter(
                Q(manager_review_status='pending') | Q(interview_schedule__manager_approval_status='pending')
            )
        elif approval_status == 'approved':
            queryset = queryset.filter(
                Q(manager_review_status='accepted') | Q(interview_schedule__manager_approval_status='approved')
            )
        elif approval_status == 'rejected':
            queryset = queryset.filter(
                Q(manager_review_status='rejected') | Q(interview_schedule__manager_approval_status='rejected')
            )
            
        from candidates.models import CandidateStatus
        if stage_name:
            stage_names_list = [s.strip() for s in stage_name.split(',')]
            queryset = queryset.filter(status__in=stage_names_list)
        else:
            default_statuses = [
                CandidateStatus.SENT_TO_CLIENT, CandidateStatus.INTERVIEW_ALIGN, 
                CandidateStatus.SELECT, CandidateStatus.OFFERED, CandidateStatus.JOINED, 
                CandidateStatus.ON_HOLD, CandidateStatus.REJECTED, 
                CandidateStatus.BACKOUT, CandidateStatus.DUPLICATE
            ]
            queryset = queryset.filter(status__in=default_statuses)
            
        queryset = queryset.select_related(
            'candidate', 'job', 'interview_schedule', 
            'current_stage', 'created_by', 'candidate__uploaded_by'
        ).order_by('-created_at')
        
        # Enforce 50 items per page for this specific view
        if hasattr(self, 'paginator') and hasattr(self.paginator, 'page_size'):
            self.paginator.page_size = 50
            
        page = self.paginate_queryset(queryset)
        apps_to_serialize = page if page is not None else queryset
        
        serializer = ApplicationListSerializer(apps_to_serialize, many=True, context={'request': request})
        
        grouped_data = {}
        for app, app_data in zip(apps_to_serialize, serializer.data):
            if not app.job:
                continue
                
            job_id = str(app.job.id)
            job_title = app.job.title
            
            if job_id not in grouped_data:
                grouped_data[job_id] = {
                    "job_id": job_id,
                    "job_title": job_title,
                    "applications": []
                }
            grouped_data[job_id]["applications"].append(app_data)
            
        final_data = list(grouped_data.values())
        
        if page is not None:
            return self.get_paginated_response(final_data)
            
        return Response(final_data)

    @action(detail=False, methods=['get'], url_path='grouped-approval-queue')
    def grouped_approval_queue(self, request):
        """Returns applications grouped by job, specifically for the approval queue.
        Pending applications are sorted to appear at the top."""
        from django.db.models import Case, When, Value, IntegerField
        
        queryset = self.filter_queryset(self.get_queryset())
        from django.db.models import Q
        queryset = queryset.annotate(
            is_pending=Case(
                When(Q(manager_review_status='pending') | Q(interview_schedule__manager_approval_status='pending'), then=Value(0)),
                default=Value(1),
                output_field=IntegerField()
            )
        ).order_by('is_pending', '-created_at')
        
        serializer = ApplicationListSerializer(queryset, many=True, context={'request': request})
        
        grouped_data = {}
        for app, app_data in zip(queryset, serializer.data):
            if not app.job:
                continue
                
            job_id = str(app.job.id)
            job_title = app.job.title
            
            if job_id not in grouped_data:
                grouped_data[job_id] = {
                    "job_id": job_id,
                    "job_title": job_title,
                    "applications": []
                }
            grouped_data[job_id]["applications"].append(app_data)
            
        return Response(list(grouped_data.values()))

    @action(detail=False, methods=['post'], url_path='bulk-review')
    def bulk_review(self, request):
        """Bulk approve/reject multiple applications."""
        application_ids = request.data.get('application_ids', [])
        status = request.data.get('status')
        notes = request.data.get('notes', '')

        if status not in ManagerReviewStatus.values:
            raise ValidationError({
                "error": "Invalid review status",
                "detail": f"Status must be one of: {ManagerReviewStatus.values}"
            })

        if not isinstance(application_ids, list) or not application_ids:
            raise ValidationError({"error": "Provide a list of application_ids"})

        applications = self.get_queryset().filter(id__in=application_ids)
        for app in applications:
            self._check_job_manager_permission(request, app.job)
        updated_count = 0

        recruiter_apps = {}
        for app in applications:
            old_status = app.manager_review_status
            
            app.manager_review_status = status
            app.manager_review_notes = notes
            if status == ManagerReviewStatus.REJECTED:
                app.status = CandidateStatus.REJECTED.value
            app.save()

            if old_status != status:
                log_action(
                    request.user, 'reviewed', 'Application', app.id,
                    f"Manager bulk review action: {status} with notes: '{notes[:60]}'"
                )
                ApplicationHistory.objects.create(
                    application=app,
                    user=request.user,
                    action=status,
                    notes=notes,
                    organization=app.organization
                )

                recruiter = app.created_by or app.candidate.uploaded_by
                if recruiter and recruiter.email:
                    if recruiter.email not in recruiter_apps:
                        recruiter_apps[recruiter.email] = {
                            "recruiter": recruiter,
                            "manager": app.job.hiring_manager or app.job.created_by,
                            "org": app.organization,
                            "apps": []
                        }
                    recruiter_apps[recruiter.email]["apps"].append(app)
                
            updated_count += 1

        # Send bulk grouped emails to each recruiter
        for email, data in recruiter_apps.items():
            try:
                send_manager_bulk_review_email(
                    recruiter=data["recruiter"],
                    manager=data["manager"],
                    apps=data["apps"],
                    status=status,
                    notes=notes,
                    from_email=request.user.email,
                    org=data["org"]
                )
            except Exception as e:
                print(f"Failed to send bulk manager review email to {email}: {e}")

        # Automatically send to client if approved
        if status == ManagerReviewStatus.ACCEPTED:
            try:
                client_res = self.send_to_client(request)
                msg = client_res.data.get("message", "Sent to client.")
                if client_res.data.get("errors"):
                    msg += f" Errors: {', '.join(client_res.data['errors'])}"
                return Response({"message": f"Successfully approved {updated_count} applications. {msg}", "status": status})
            except Exception as e:
                return Response({"message": f"Successfully approved {updated_count} applications, but auto-send to client failed: {str(e)}", "status": status})

        return Response({"message": f"Successfully updated {updated_count} applications", "status": status})


def send_manager_bulk_review_email(recruiter, manager, apps, status, notes, from_email, org):
    manager_name = manager.name if manager else "A Manager"
    manager_email = manager.email if manager else ""
    frontend_base = getattr(settings, 'FRONTEND_URL', getattr(settings, 'FRONTEND_BASE_URL', 'https://recruitos.jmstech.co'))
    
    app_list = []
    for app in apps:
        app_list.append({
            "candidate_name": app.candidate.candidate_name,
            "job_title": app.job.title,
            "url": f"{frontend_base}/positions/{app.job.id}/pipeline"
        })
        
    approvals_url = f"{frontend_base}/approvals/{apps[0].job.id}" if apps else f"{frontend_base}/approvals"
        
    context = {
        "recruiter": recruiter,
        "manager_name": manager_name,
        "manager_email": manager_email,
        "status": status,
        "notes": notes,
        "app_list": app_list,
        "org_name": org.name if org else "RecruitOS",
        "approvals_url": approvals_url,
        "plain_message": f"A total of {len(apps)} applications have been reviewed with the status {status}.\nPlease review the updated applications and proceed with the next steps accordingly."
    }

    send_org_email(
        organization=org,
        subject=f"Bulk Candidate Review: {len(apps)} applications {status.upper()}",
        template_name="manager_bulk_review",
        context=context,
        recipient_list=[recruiter.email],
        from_email_override=from_email
    )

def send_manager_review_email(application, from_email=None):
    recruiter = application.created_by or application.candidate.uploaded_by
    if not recruiter:
        print("No recruiter associated with application. Skipping email.")
        return

    manager = application.job.hiring_manager or application.job.created_by
    manager_name = manager.name if manager else "A Manager"
    manager_email = manager.email if manager else ""

    frontend_base = getattr(settings, 'FRONTEND_URL', getattr(settings, 'FRONTEND_BASE_URL', 'https://recruitos.jmstech.co'))
    url = f"{frontend_base}/approvals/{application.job.id}"

    context = {
        "recruiter": recruiter,
        "candidate": application.candidate,
        "job": application.job,
        "manager_name": manager_name,
        "manager_email": manager_email,
        "status": application.manager_review_status,
        "notes": application.manager_review_notes,
        "url": url,
        "org_name": application.organization.name if application.organization else "RecruitOS",
        "plain_message": f"{application.candidate.candidate_name} has been reviewed and the current status is {application.manager_review_status}.\nPlease take note of the update and proceed with the next required action.",
        "notification_name": application.candidate.candidate_name,
        "notification_event": f"Review {application.manager_review_status.upper()}",
        "notification_process": "Manager Review"
    }

    send_org_email(
        organization=application.organization,
        subject=f"Candidate Review: {application.candidate.candidate_name} — {application.manager_review_status.upper()}",
        template_name="manager_review",
        context=context,
        recipient_list=[recruiter.email],
        from_email_override=from_email
    )


def send_candidate_status_update_email(application, action, notes, recruiter):
    manager = application.job.hiring_manager or application.job.created_by
    if not manager or not manager.email:
        return

    frontend_base = getattr(settings, 'FRONTEND_URL', getattr(settings, 'FRONTEND_BASE_URL', 'https://recruitos.jmstech.co'))
    url = f"{frontend_base}/positions/{application.job.id}/pipeline"

    context = {
        "manager_name": manager.name,
        "candidate_name": application.candidate.candidate_name,
        "job_title": application.job.title,
        "action": action,
        "notes": notes,
        "recruiter_name": recruiter.name,
        "url": url,
        "org_name": application.organization.name if application.organization else "RecruitOS",
        "plain_message": f"The status/stage of {application.candidate.candidate_name} for {application.job.title} has been updated by the recruiter.\nPlease review the update and proceed with the appropriate next steps.",
        "notification_name": application.candidate.candidate_name,
        "notification_event": action,
        "notification_process": "Status Update"
    }

    send_org_email(
        organization=application.organization,
        subject=f"Candidate Update: {application.candidate.candidate_name} — {application.job.title}",
        template_name="candidate_status_update",
        context=context,
        recipient_list=[manager.email],
        from_email_override=recruiter.email
    )

class CalendarEventsView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        start_date = request.query_params.get('start_date')
        end_date   = request.query_params.get('end_date')

        if not start_date or not end_date:
            raise ValidationError({"error": "start_date and end_date are required"})

        user = request.user

        interviews_qs = InterviewSchedule.objects.filter(
            is_deleted=False,
            date__gte=start_date,
            date__lte=end_date,
            application__is_deleted=False,
            application__candidate__is_deleted=False,
            organization=user.organization
        )
        applications_qs = Application.objects.filter(
            share_date__gte=start_date,
            share_date__lte=end_date,
            is_deleted=False,
            organization=user.organization
        )

        if user.role in [UserRole.MANAGER, UserRole.RECRUITER]:
            # Managers and recruiters can see all events in their organization
            pass

        events_by_date = {}

        for interview in interviews_qs:
            date_str = interview.date.isoformat()
            events_by_date.setdefault(date_str, []).append({
                "type": "interview",
                "candidate_name": interview.application.candidate.candidate_name,
                "job_title": interview.application.job.title,
                "time": str(interview.time),
                "mode": interview.mode
            })

        for application in applications_qs:
            if application.share_date:
                date_str = application.share_date.isoformat()
                events_by_date.setdefault(date_str, []).append({
                    "type": "share_date",
                    "candidate_name": application.candidate.candidate_name,
                    "job_title": application.job.title
                })

        response_data = [{"date": k, "events": v} for k, v in events_by_date.items()]
        return Response(response_data)

from accounts.models import Organization

class TalentPoolPublicUploadView(APIView):
    """
    Public (AllowAny) endpoint for talent pool resume submissions.
    Supports ?org_id=... query param (or in POST data) for unauthenticated submissions.
    Creates Candidate record synchronously with form/resume data; enqueues
    background_parse_resume via TASK_QUEUE for AI enrichment + org-scoped duplicate
    detection. No blocking OpenAI calls on request thread. Returns immediately with
    background_parsing=True. Matches updated Candidate model (no per-job CTC/notice).
    """
    permission_classes = [permissions.IsAuthenticated]
    parser_classes     = [MultiPartParser, FormParser]

    def get(self, request):
        """Optional GET to return public upload info or validate org (e.g. from job link).
        Updated to support AllowAny + org_id query param for true public talent pool submissions.
        """
        org_id = request.query_params.get('org_id')
        if org_id:
            try:
                org = Organization.objects.get(id=org_id)
                return Response({"organization": {"id": str(org.id), "name": org.name}})
            except Organization.DoesNotExist:
                return Response({"error": "Organization not found"}, status=404)
        user = request.user
        if user.is_authenticated:
            try:
                org = Organization.objects.get(id=user.organization.id)
                return Response({"organization": {"id": str(org.id), "name": org.name}})
            except Organization.DoesNotExist:
                pass
        return Response({
            "message": "POST name, email, phone, resume, org_id to submit to talent pool.",
            "note": "org_id query param or authenticated user required for scoping."
        })

    def post(self, request):
        resumes = request.FILES.getlist('resume')
        if not resumes:
            raise ValidationError({"error": "No resume files provided. Use the 'resume' key."})

        user = request.user
        from accounts.models import Organization
        try:
            organization = Organization.objects.get(id=user.organization.id)
        except Organization.DoesNotExist:
            raise ValidationError({"error": "Organization not found"})

        results = []
        successful_count = 0
        failed_count = 0

        for resume in resumes:
            ai_parsed = False
            parsed_data = {}
            # For single uploads, respect form data overrides. For batch, ignore them.
            if len(resumes) == 1:
                name = request.data.get("name") or request.data.get("candidate_name", "Unnamed Candidate")
                email = (request.data.get("email", "") or "").strip().lower()
                phone = request.data.get("phone") or request.data.get("contact", "")
                current_profile = request.data.get("current_profile", None)
                current_company = request.data.get("current_company", None)
                experience = request.data.get("experience", None)
                current_location = request.data.get("current_location", None)
                education = request.data.get("education", [])
                skills = request.data.get("skills", [])
            else:
                name, email, phone = "Unnamed Candidate", "", ""
                current_profile, current_company, experience, current_location = None, None, None, None
                education, skills = [], []

            try:
                from .utils import parse_resume_task
                parsed = parse_resume_task(resume, organization=organization)
                if isinstance(parsed, dict) and "error" not in parsed:
                    ai_parsed = True
                    parsed_data = parsed
                    name = parsed.get("candidate_name") or parsed.get("name") or parsed.get("profile_name") or name
                    email = (parsed.get("email") or email or "").strip().lower()
                    phone = parsed.get("contact") or parsed.get("phone_number") or parsed.get("phone") or phone
                    current_profile = parsed.get("current_profile") or parsed.get("title") or current_profile
                    current_company = parsed.get("current_company") or parsed.get("current_employer") or current_company
                    experience = parsed.get("experience") or experience
                    current_location = parsed.get("current_location") or parsed.get("location") or current_location
                    if isinstance(parsed.get("education"), (list, dict)):
                        education = parsed.get("education")
                    skills = parsed.get("skills") or skills
            except Exception as e:
                parsed_data = {"parse_error": str(e)}

            # If name wasn't found or parsing failed, fallback to the filename (without extension)
            if name == "Unnamed Candidate" or not name.strip():
                from pathlib import Path
                name = Path(getattr(resume, "name", "Unnamed Candidate")).stem

            # Rewind file pointer
            try:
                resume.seek(0)
            except (AttributeError, OSError):
                pass

            # Normalize for JSONFields in model
            if not isinstance(skills, list):
                skills = [s.strip() for s in str(skills).split(",") if s.strip()] if skills else []
            if not isinstance(education, (list, dict)):
                education = [education] if education and str(education).strip() else []

            # Duplicate handling
            from .utils import _find_existing_candidate
            existing = _find_existing_candidate(email=email, phone=phone, organization=organization)
            is_duplicate = bool(existing) or parsed_data.get("duplicate", False)
            duplicate_of = existing
            if not duplicate_of and parsed_data.get("existing_candidate_id"):
                try:
                    duplicate_of = Candidate.objects.get(
                        id=parsed_data.get("existing_candidate_id"),
                        organization=organization,
                        is_deleted=False
                    )
                except (Candidate.DoesNotExist, ValueError, TypeError):
                    pass

            try:
                # Create candidate
                candidate = Candidate.objects.create(
                    candidate_name=name,
                    profile_name=name,
                    current_profile=current_profile or "Not specified",
                    current_company=current_company or "Not specified",
                    experience=experience or "Not specified",
                    current_location=current_location or "Not specified",
                    education=education,
                    contact=phone,
                    email=email,
                    skills=skills,
                    resume=resume,
                    resume_file_name=getattr(resume, "name", "resume.pdf"),
                    organization=organization,
                    uploaded_by=user if user.is_authenticated else None,
                    is_duplicate=is_duplicate,
                    duplicate_of=duplicate_of,
                )

                log_action(
                    user,
                    'created',
                    'Candidate',
                    candidate.id,
                    f"Resume upload by {name} {'(AI-parsed)' if ai_parsed else '(form)'}",
                    organization=organization
                )
                simulate_resume_submission_notification(candidate.id)

                result_item = {
                    "filename": getattr(resume, "name", "resume.pdf"),
                    "status": "success",
                    "candidate_id": str(candidate.id),
                    "ai_parsed": ai_parsed,
                    "candidate": CandidateDetailSerializer(candidate).data,
                }
                if is_duplicate or parsed_data.get("duplicate"):
                    result_item["note"] = parsed_data.get("message", "Duplicate detected in pool")
                
                results.append(result_item)
                successful_count += 1
            except Exception as e:
                results.append({
                    "filename": getattr(resume, "name", "resume.pdf"),
                    "status": "failed",
                    "error": str(e)
                })
                failed_count += 1

        # Response logic
        any_unparsed = failed_count > 0 or any(not r.get("ai_parsed", False) for r in results if r["status"] == "success")
        
        if any_unparsed:
            final_msg = "Resume is not parsed. Please edit manually in candidate list"
        else:
            final_msg = "Resume submitted successfully! please check in candidate list"

        response_data = {
            "message": final_msg,
            "total_processed": len(resumes),
            "successful": successful_count,
            "failed": failed_count,
            "results": results
        }
        return Response(response_data, status=201)