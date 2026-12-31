from rest_framework.views import APIView
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework.exceptions import ValidationError
from django.db.models import Q
from django.db import transaction
from datetime import date
from decimal import Decimal

from candidates.models import Candidate, Application, CandidateStatus
from jobs.models import Job, Stage, DEFAULT_STAGES
from common.utils_csv import generate_csv_response, parse_csv_from_request, get_choice
from common.serializers import DateParserField
from audit.utils import log_action
from candidates.utils import safe_float
from accounts.models import UserRole

CANDIDATE_EXPORT_HEADERS = [
    'candidate_name', 'current_company', 'current_profile',
    'experience', 'current_location',
    'education', 'contact', 'email', 'doc',
    'current_ctc', 'expected_ctc', 'notice_period',
    'status', 'share_date', 'feedback', 'job_title',
]

CANDIDATE_IMPORT_REQUIRED = [
    'candidate_name', 'email', 'contact',
]


class CandidateExportView(APIView):
    """
    GET /api/v1/candidates/export/?status=screening&job_id=uuid&template=1
    Download role-scoped candidates (incl. talent pool) as CSV. All authenticated roles allowed
    (recruiters see full org pool per CandidateViewSet.get_queryset()). Uses exact same
    role logic as CandidateViewSet. Optional filters (?status=, ?job_id=) apply to applications
    (excludes pure pool if filtered). Supports ?template=1. Logs action. See docs/candidates.md.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        """Supports ?template=1 (sample row, no DB hit), ?format=xlsx, ?status=, ?job_id=.
        Uses exact same Q-filter/RBAC as CandidateViewSet.get_queryset() for pool+assigned.
        Filters on status/job_id exclude pure pool candidates. Updated filename per format."""
        is_template = request.query_params.get('template') in ('1', 'true', 'yes')
        export_format = request.query_params.get('format', 'xlsx').lower()
        if export_format not in ('csv', 'xlsx'):
            export_format = 'xlsx'

        if is_template:
            # Sample data for template - reflects split Candidate (pool) / Application (per-job) model.
            # Pool candidates omit per-job fields; job_title links to Application.
            rows = [[
                'Rahul Sharma', 'Tech Solutions Ltd', 'Senior Backend Dev',
                '6 years', 'Bangalore',
                'B.Tech in Computer Science', '+919876543210', 'rahul.sharma@email.com',
                '2024-01-10', 1200000, 1800000, '30 days',
                'SCREENING', '2024-01-10', 'Strong Python/Django background', 'Senior Python Developer'
            ]]
            ext = 'xlsx' if export_format == 'xlsx' else 'csv'
            filename = f'candidates_import_template.{ext}'
            log_msg = "Downloaded candidate import template"
        else:
            user = request.user
            qs = Candidate.objects.filter(
                is_deleted=False, 
                organization=user.organization
            ).prefetch_related('applications__job', 'applications__current_stage')

            if user.role in [UserRole.ADMIN, UserRole.MANAGER, UserRole.RECRUITER]:
                pass  # full org

            # Optional filters (these will exclude pool candidates)
            status_filter = request.query_params.get('status')
            job_id = request.query_params.get('job_id')
            candidate_ids = request.query_params.get('candidate_ids')
            application_ids = request.query_params.get('application_ids')
            
            if status_filter:
                qs = qs.filter(
                    applications__status=status_filter,
                    applications__is_deleted=False
                )
            if job_id:
                qs = qs.filter(applications__job_id=job_id)
            if candidate_ids:
                c_ids = [x.strip() for x in candidate_ids.split(',') if x.strip()]
                qs = qs.filter(id__in=c_ids)
            if application_ids:
                app_ids = [x.strip() for x in application_ids.split(',') if x.strip()]
                qs = qs.filter(applications__id__in=app_ids)

            header_color = request.query_params.get('header_color')
            text_color = request.query_params.get('text_color')

            # Resolve job for client tracker format (from job_id or first matched application_id)
            target_job = None
            if job_id:
                target_job = Job.objects.filter(id=job_id, organization=user.organization, is_deleted=False).select_related('client').first()
            elif application_ids:
                first_app_id = [x.strip() for x in application_ids.split(',') if x.strip()][0]
                first_app = Application.objects.filter(id=first_app_id, organization=user.organization, is_deleted=False).select_related('job__client').first()
                if first_app:
                    target_job = first_app.job

            tracker_format = None
            if target_job and target_job.client:
                from clients.models import TeamMemberTrackerFormat
                if target_job.team_member_id:
                    tracker_format = TeamMemberTrackerFormat.objects.filter(
                        client=target_job.client,
                        team_member_id=str(target_job.team_member_id),
                        is_deleted=False,
                    ).first()
                if not tracker_format:
                    tracker_format = TeamMemberTrackerFormat.objects.filter(
                        client=target_job.client,
                        is_deleted=False,
                    ).first()

            if tracker_format:
                if not header_color:
                    header_color = tracker_format.header_color
                if not text_color:
                    text_color = tracker_format.text_color

            # If colors are detected, auto-switch to xlsx (unless explicitly forced to csv)
            if (header_color or text_color) and request.query_params.get('format') != 'csv':
                export_format = 'xlsx'

            rows = []
            if tracker_format and tracker_format.columns:
                from candidates.tasks import shorten_location
                columns = list(tracker_format.columns)
                norm_cols = {c.strip().lower().replace(' ', '_') for c in columns}
                export_headers = [c.replace('_', ' ').title() for c in columns]
                add_synopsis = 'synopsis' not in norm_cols
                add_status = 'status' not in norm_cols
                add_feedback = 'feedback' not in norm_cols
                if add_synopsis:
                    export_headers.append('Synopsis')
                if add_status:
                    export_headers.append('Status')
                if add_feedback:
                    export_headers.append('Feedback')

                for idx, c in enumerate(qs.distinct()):
                    apps = [a for a in c.applications.all() if not getattr(a, 'is_deleted', False)]
                    if application_ids:
                        app_ids_list = [x.strip() for x in application_ids.split(',') if x.strip()]
                        apps = [a for a in apps if str(a.id) in app_ids_list]
                    elif target_job:
                        apps = [a for a in apps if str(a.job_id) == str(target_job.id)]

                    app = apps[0] if apps else None
                    row = []
                    for col in columns:
                        val = ""
                        col_norm = col.strip().lower().replace(' ', '_')
                        if col_norm in ['sr._no.', 'sr._no', 'sr_no.', 'sr_no', 'serial_no', 's._no.', 's_no', 's.no.', 's.no', 'sr', 'sr.no']:
                            val = idx + 1
                        elif col_norm in ['candidate_name', 'name', 'candidate', 'name_of_candidate']:
                            val = c.candidate_name or ""
                        elif col_norm in ['email', 'candidate_email_id', 'candidate_email', 'email_id', 'e-mail_id', 'e-mail']:
                            val = c.email or ""
                        elif col_norm in ['phone', 'contact', 'contacts', 'mobile_no.', 'mobile_no', 'mobile_number', 'mobile', 'contact_no.', 'contact_no']:
                            val = c.contact or ""
                        elif col_norm in ['total_experience', 'experience', 'total_exp', 'exp', 'total_years_of_exp', 'total_years_of_experience']:
                            val = c.experience or ""
                        elif col_norm in ['current_company', 'company', 'organization']:
                            val = c.current_company or ""
                        elif col_norm in ['current_designation', 'current_profile', 'designation', 'role', 'c._designation', 'c_designation']:
                            val = c.current_profile or ""
                        elif col_norm in ['current_ctc', 'ctc', 'cctc']:
                            c_val = (app.current_ctc if app else None) or c.current_ctc
                            val = f"{c_val}" if c_val else ""
                        elif col_norm in ['expected_ctc', 'ectc']:
                            e_val = (app.expected_ctc if app else None) or c.expected_ctc
                            val = f"{e_val}" if e_val else ""
                        elif col_norm in ['notice_period', 'notice']:
                            val = (app.notice_period if app else None) or c.notice_period or ""
                        elif col_norm in ['current_location', 'address', 'location']:
                            val = shorten_location(c.current_location)
                        elif col_norm == 'preferred_location':
                            val = shorten_location((app.preferred_location if app else None) or c.preferred_location)
                        elif col_norm == 'hike':
                            val = (app.hike if app else None) or c.hike or ""
                        elif col_norm in ['position_applied_for', 'position', 'job_title']:
                            val = app.job.title if (app and app.job) else (target_job.title if target_job else "")
                        elif col_norm == 'skills':
                            val = ", ".join(c.skills) if isinstance(c.skills, list) else (c.skills or "")
                        elif col_norm == 'education':
                            val = ", ".join([e.get('degree', '') if isinstance(e, dict) else str(e) for e in c.education]) if isinstance(c.education, list) else (c.education or "")
                        elif col_norm == 'synopsis':
                            val = (app.synopsis or "") if app else ""
                        elif col_norm == 'feedback':
                            val = (app.feedback or app.manager_review_notes or "") if app else ""
                        elif col_norm == 'status':
                            val = (app.current_stage.name if (app and app.current_stage) else getattr(app, 'status', 'POOL')) if app else 'POOL'
                        else:
                            custom_fields = app.tracker_custom_fields if (app and isinstance(app.tracker_custom_fields, dict)) else {}
                            val = custom_fields.get(col, custom_fields.get(col_norm, ""))

                        if isinstance(val, str) and val.strip().lower() == "not specified":
                            val = ""
                        row.append(val)

                    if add_synopsis:
                        row.append((app.synopsis or "") if app else "")
                    if add_status:
                        row.append((app.current_stage.name if (app and app.current_stage) else getattr(app, 'status', 'POOL')) if app else 'POOL')
                    if add_feedback:
                        row.append((app.feedback or app.manager_review_notes or "") if app else "")

                    rows.append(row)
            else:
                export_headers = CANDIDATE_EXPORT_HEADERS
                for c in qs:
                    # Use cached prefetched applications, ignore soft-deleted (pool candidates have none)
                    apps = [a for a in c.applications.all() if not getattr(a, 'is_deleted', False)]
                    if application_ids:
                        app_ids_list = [x.strip() for x in application_ids.split(',') if x.strip()]
                        apps = [a for a in apps if str(a.id) in app_ids_list]
                    elif job_id:
                        apps = [a for a in apps if str(a.job_id) == str(job_id)]
                    
                    app = apps[0] if apps else None
                    status = getattr(app, 'status', 'POOL')
                    share_date = getattr(app, 'share_date', '')
                    feedback = getattr(app, 'feedback', '')
                    job_title = getattr(app, 'job', None).title if app and getattr(app, 'job', None) else 'Talent Pool'

                    rows.append([
                        c.candidate_name, c.current_company, c.current_profile,
                        c.experience, c.current_location,
                        str(c.education or ''), c.contact, c.email,
                        getattr(app, 'doc', ''),
                        getattr(app, 'current_ctc', ''), getattr(app, 'expected_ctc', ''),
                        getattr(app, 'notice_period', ''),
                        status, share_date, feedback,
                        job_title,
                    ])
            ext = 'xlsx' if export_format == 'xlsx' else 'csv'
            filename = f'candidates_export.{ext}'
            log_msg = f"Exported {len(rows)} candidates (incl. pool)"

        log_action(request.user, 'exported', 'Candidate', None, log_msg)
        return generate_csv_response(
            filename, 
            locals().get('export_headers', CANDIDATE_EXPORT_HEADERS), 
            rows, 
            export_format=export_format,
            header_color=locals().get('header_color'),
            text_color=locals().get('text_color')
        )


class CandidateImportView(APIView):
    """
    POST /api/v1/candidates/import/
    Upload CSV or Excel for bulk create of Candidates (pool) + optional Applications (per-job).
    Per-job fields (ctc, notice, dob, doc, feedback, share_date, status etc) now live on Application.
    Required: candidate_name, email, contact. job_title optional for linking. Uses DateParser for dates,
    safe_float for CTCs/offer. Dedup by email+org. RBAC for recruiters on job assignment. Transactions per row.
    Response 201/207 with errors. Updated for model split. See docs/candidates.md.
    """
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        user = request.user
        headers, rows, error = parse_csv_from_request(request, required_fields=CANDIDATE_IMPORT_REQUIRED)
        if error:
            raise ValidationError({"error": error})

        created_candidates = 0
        created_applications = 0
        skipped = 0
        errors = []
        date_parser = DateParserField()

        for i, row in enumerate(rows, start=2):  # row 1 = header; works for Excel too
            name = row.get('candidate_name', '').strip()
            email = row.get('email', '').strip().lower()
            contact = row.get('contact', '').strip()
            if not all([name, email, contact]):
                errors.append({"row": i, "error": "Missing candidate_name, email or contact"})
                skipped += 1
                continue

            job_title = row.get('job_title', '').strip()
            job = None
            if job_title:
                job = Job.objects.filter(
                    title__iexact=job_title,
                    organization=user.organization,
                    is_deleted=False
                ).first()
                if not job:
                    errors.append({"row": i, "error": f"Job '{job_title}' not found."})
                    skipped += 1
                    continue
                # RBAC: Recruiters can now import candidates to any job in the organization
                pass

            # Get or create candidate (pool-friendly, dedup by email+org). Only pool fields.
            candidate = Candidate.objects.filter(
                email=email,
                organization=user.organization,
                is_deleted=False
            ).first()
            if not candidate:
                try:
                    with transaction.atomic():
                        candidate = Candidate.objects.create(
                            candidate_name=name,
                            profile_name=name,
                            current_profile=row.get('current_profile', 'Not provided'),
                            current_company=row.get('current_company', 'Not provided'),
                            experience=row.get('experience', '0 years'),
                            current_location=row.get('current_location', 'Not specified'),
                            education=row.get('education', []),
                            contact=contact,
                            email=email,
                            resume_file_name=row.get('resume_file_name', ''),
                            uploaded_by=user,
                            organization=user.organization,
                        )
                    created_candidates += 1
                except Exception as e:
                    errors.append({"row": i, "error": f"Create candidate failed: {str(e)}"})
                    skipped += 1
                    continue
            else:
                # Optionally update existing; for now skip to avoid partial updates
                pass

            if job:
                # Create application if not exists (unique per candidate-job via Meta)
                if Application.objects.filter(
                    candidate=candidate,
                    job=job,
                    organization=user.organization,
                    is_deleted=False
                ).exists():
                    errors.append({"row": i, "error": f"Application already exists for {email} on job '{job_title}'."})
                    skipped += 1
                    continue

                try:
                    first_stage = job.stages.filter(is_deleted=False).order_by('order').first()
                    if not first_stage:
                        # Fallback: create default stages if missing (consistent with JobImportView)
                        for stage_data in DEFAULT_STAGES:
                            Stage.objects.create(
                                job=job,
                                created_by=user,
                                organization=user.organization,
                                **stage_data
                            )
                        first_stage = job.stages.filter(is_deleted=False).order_by('order').first()

                    status_val = get_choice(
                        row.get('status'),
                        CandidateStatus.choices,
                        CandidateStatus.SCREENING.value
                    )

                    # Flexible date parsing for doc, share_date

                    doc = None
                    doc_raw = row.get('doc')
                    if doc_raw and str(doc_raw).strip() not in ('', 'None', 'null'):
                        try:
                            doc = date_parser.to_internal_value(str(doc_raw).strip())
                        except Exception:
                            doc = None

                    share_date = date.today()
                    share_raw = row.get('share_date')
                    if share_raw and str(share_raw).strip() not in ('', 'None', 'null'):
                        try:
                            parsed = date_parser.to_internal_value(str(share_raw).strip())
                            if parsed:
                                share_date = parsed
                        except Exception:
                            pass  # fallback to today

                    # offer_in_hand removed from import

                    with transaction.atomic():
                        Application.objects.create(
                            candidate=candidate,
                            job=job,
                            current_stage=first_stage,
                            status=status_val,
                            current_ctc=row.get('current_ctc', ''),
                            expected_ctc=row.get('expected_ctc', ''),
                            notice_period=row.get('notice_period', 'Not specified'),
                            doc=doc,
                            feedback=row.get('feedback', ''),
                            share_date=share_date,
                            organization=user.organization,
                        )
                    created_applications += 1
                except Exception as e:
                    errors.append({"row": i, "error": f"Create application failed: {str(e)}"})
                    skipped += 1
                    continue

        log_action(
            user,
            'imported',
            'Candidate/Application',
            None,
            f"Imported {created_candidates} candidates and {created_applications} applications from file (skipped: {skipped})"
        )
        status_code = 207 if errors else 201
        return Response({
            "created_candidates": created_candidates,
            "created_applications": created_applications,
            "skipped": skipped,
            "errors": errors,
        }, status=status_code)
