from rest_framework import viewsets, permissions
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.exceptions import ValidationError, NotFound
from rest_framework.filters import SearchFilter, OrderingFilter
from django_filters.rest_framework import DjangoFilterBackend
from django.utils import timezone
from django.db.models import Q

from jobs.models import Job, Stage, DEFAULT_STAGES, JobStatus
from jobs.serializers import JobListSerializer, JobDetailSerializer, StageSerializer
from jobs.filters import JobFilterSet
from common.permissions import IsAdminOrManager, IsAdmin
from accounts.models import User, UserRole
from accounts.serializers import UserBriefSerializer
from audit.utils import log_action
from accounts.email_utils import send_org_email
from django.conf import settings
class JobViewSet(viewsets.ModelViewSet):
    filter_backends  = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_class  = JobFilterSet
    search_fields    = ['title', 'description', 'location', 'code', 'status', 'created_by__name']
    ordering_fields  = ['title', 'created_at', 'target_closing_date', 'priority', 'status']
    ordering         = ['-created_at']

    def get_serializer_class(self):
        if self.action == 'list':
            return JobListSerializer
        return JobDetailSerializer

    def get_queryset(self):
        user = self.request.user
        qs = Job.objects.filter(is_deleted=False, organization=user.organization)
        if user.role in [UserRole.ADMIN, UserRole.MANAGER, UserRole.RECRUITER]:
            return qs
        return Job.objects.none()

    def get_permissions(self):
        if self.action in ['list', 'retrieve', 'upload_link', 'pipeline']:
            return [permissions.IsAuthenticated()]
        if self.action == 'destroy':
            return [IsAdmin()]
        # Mutating actions restricted to admin/manager (create, update, status, stages, manage_recruiters)
        return [IsAdminOrManager()]

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())

        # Calculate stats for the filtered jobs
        from django.db.models import Count, Q, Exists, OuterRef
        from candidates.models import Application

        # Default chronology: jobs with any pending approval first, then most recent (-created_at)
        if not request.query_params.get('ordering'):
            try:
                pending_apps_subquery = Application.objects.filter(
                    job_id=OuterRef('pk'),
                    is_deleted=False,
                ).filter(
                    Q(manager_review_status='pending') | Q(interview_schedule__manager_approval_status='pending')
                )
                queryset = queryset.annotate(
                    has_pending=Exists(pending_apps_subquery)
                ).order_by('-has_pending', '-created_at')
            except Exception as e:
                import logging
                logging.getLogger(__name__).warning(f"Pending-first job ordering failed, falling back to -created_at: {e}")
                queryset = queryset.order_by('-created_at')
        
        job_ids = queryset.values_list('id', flat=True)
        
        stats = Application.objects.filter(job_id__in=job_ids, is_deleted=False).aggregate(
            pending_count=Count('id', filter=Q(manager_review_status='pending') | Q(interview_schedule__manager_approval_status='pending')),
            approved_count=Count('id', filter=Q(manager_review_status='accepted') | Q(interview_schedule__manager_approval_status='approved')),
            rejected_count=Count('id', filter=Q(manager_review_status='rejected') | Q(interview_schedule__manager_approval_status='rejected'))
        )
        
        approval_stats = [
            {"status": "pending", "count": stats['pending_count'] or 0},
            {"status": "approved", "count": stats['approved_count'] or 0},
            {"status": "rejected", "count": stats['rejected_count'] or 0}
        ]

        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            response = self.get_paginated_response(serializer.data)
            response.data['approval_stats'] = approval_stats
            return response

        serializer = self.get_serializer(queryset, many=True)
        return Response({
            "results": serializer.data,
            "approval_stats": approval_stats
        })

    def _notify_new_recruiters(self, job, new_recruiters):
        if not new_recruiters:
            return
            
        try:
            frontend_base = getattr(settings, 'FRONTEND_URL', getattr(settings, 'FRONTEND_BASE_URL', 'https://recruitos.jmstech.co'))
            url = f"{frontend_base}/positions/{job.id}"
            
            emails = [r.email for r in new_recruiters if r.email]
            names = [r.name for r in new_recruiters if r.name]
            
            if not emails:
                return
                
            if len(names) == 1:
                recruiter_names = names[0]
            else:
                recruiter_names = "Team"
            
            context = {
                'recruiter_name': recruiter_names,
                'job_title': job.title,
                'assigner_name': self.request.user.name,
                'url': url,
                'plain_message': f"You have been assigned a new job: {job.title}.\nPlease review the job details and begin the required recruitment activity at the earliest.",
            }
            client_name_suffix = f" - {job.client.company_name}" if getattr(job, 'client', None) and getattr(job.client, 'company_name', None) else ""
            location_suffix = f" - {job.location}" if getattr(job, 'location', None) else ""
            send_org_email(
                organization=job.organization,
                subject=f"New Job Assignment: {job.title}{client_name_suffix}{location_suffix}",
                template_name='job_assigned',
                context=context,
                recipient_list=emails,
                from_email_override=self.request.user.email,
            )
        except Exception:
            pass

    def perform_create(self, serializer):
        job = serializer.save(created_by=self.request.user, organization=self.request.user.organization)
        
        # Notify if any recruiters were assigned during creation
        new_recruiters = set(job.assigned_recruiters.all())
        if new_recruiters:
            self._notify_new_recruiters(job, new_recruiters)
        else:
            emails = list(User.objects.filter(organization=job.organization, is_active=True).exclude(id=self.request.user.id).values_list('email', flat=True))
            if emails:
                try:
                    frontend_base = getattr(settings, 'FRONTEND_URL', getattr(settings, 'FRONTEND_BASE_URL', 'https://recruitos.jmstech.co'))
                    url = f"{frontend_base}/positions/{job.id}"
                    
                    context = {
                        'job_title': job.title,
                        'creator_name': self.request.user.name,
                        'url': url,
                        'plain_message': f"A new job '{job.title}' was created by {self.request.user.name}.",
                        'notification_name': 'Job Created',
                        'notification_event': 'job_created',
                        'notification_process': 'job_management',
                    }
                    client_name_suffix = f" - {job.client.company_name}" if getattr(job, 'client', None) and getattr(job.client, 'company_name', None) else ""
                    location_suffix = f" - {job.location}" if getattr(job, 'location', None) else ""
                    send_org_email(
                        organization=job.organization,
                        subject=f"New Job Created: {job.title}{client_name_suffix}{location_suffix}",
                        template_name='job_created_unassigned',
                        context=context,
                        recipient_list=emails,
                        from_email_override=self.request.user.email,
                    )
                except Exception:
                    pass

        log_action(self.request.user, 'created', 'Job', job.id, f"Created job '{job.title}'")

    def perform_update(self, serializer):
        job_instance = self.get_object()
        old_recruiters = set(job_instance.assigned_recruiters.all())
        
        job = serializer.save()
        
        new_recruiters = set(job.assigned_recruiters.all()) - old_recruiters
        if new_recruiters:
            self._notify_new_recruiters(job, new_recruiters)
            
        log_action(self.request.user, 'updated', 'Job', job.id, f"Updated job '{job.title}'")

    def perform_destroy(self, instance):
        instance.is_deleted = True
        instance.deleted_at = timezone.now()
        instance.save()
        log_action(self.request.user, 'deleted', 'Job', instance.id, f"Deleted job '{instance.title}'")

    @action(detail=False, methods=['delete'], url_path='bulk-delete')
    def bulk_delete(self, request):
        """Bulk soft-delete jobs."""
        job_ids = request.data.get('job_ids', [])
        if not isinstance(job_ids, list) or not job_ids:
            return Response({"error": "job_ids must be a non-empty list."}, status=400)

        jobs = Job.objects.filter(
            id__in=job_ids,
            organization=self.request.user.organization,
            is_deleted=False
        )
        
        count = jobs.count()
        if count == 0:
            return Response({"error": "No valid jobs found to delete."}, status=404)

        jobs.update(is_deleted=True, deleted_at=timezone.now())
        log_action(
            self.request.user, 'deleted', 'Job', None,
            f"Bulk deleted {count} jobs"
        )
        return Response({"message": f"Successfully deleted {count} jobs."}, status=200)

    @action(detail=True, methods=['patch'], url_path='status')
    def change_status(self, request, pk=None):
        job = self.get_object()
        status_val = request.data.get('status')
        if status_val in dict(JobStatus.choices):
            job.status = status_val
            job.save()
            log_action(self.request.user, 'updated', 'Job', job.id, f"Status changed to {status_val}")
            return Response({'status': job.status})
        raise ValidationError({"error": "Invalid status"})

    @action(detail=True, methods=['post'], url_path='stages')
    def add_stage(self, request, pk=None):
        job = self.get_object()
        serializer = StageSerializer(data=request.data)
        if serializer.is_valid():
            stage = serializer.save(
                job=job,
                created_by=request.user,
                organization=job.organization
            )
            log_action(request.user, 'created', 'Stage', stage.id, f"Added stage '{stage.name}' to job '{job.title}'")
            return Response(serializer.data, status=201)
        raise ValidationError(serializer.errors)

    @action(detail=True, methods=['patch', 'delete'], url_path=r'stages/(?P<sid>[^/.]+)')
    def manage_stage(self, request, pk=None, sid=None):
        job = self.get_object()
        try:
            stage = Stage.objects.get(id=sid, job=job, is_deleted=False)
        except Stage.DoesNotExist:
            raise NotFound({"error": "Stage not found"})

        if request.method == 'PATCH':
            serializer = StageSerializer(stage, data=request.data, partial=True)
            if serializer.is_valid():
                serializer.save()
                log_action(request.user, 'updated', 'Stage', stage.id, f"Updated stage '{stage.name}'")
                return Response(serializer.data)
            raise ValidationError(serializer.errors)
        elif request.method == 'DELETE':
            if stage.applications.filter(is_deleted=False).exists():
                raise ValidationError({"error": "Cannot delete stage with candidates"})
            stage.is_deleted = True
            stage.deleted_at = timezone.now()
            stage.save()
            log_action(request.user, 'deleted', 'Stage', stage.id, f"Deleted stage '{stage.name}'")
            return Response(status=204)

    @action(detail=True, methods=['post'], url_path='recruiters')
    def manage_recruiters(self, request, pk=None):
        """Bulk set assigned recruiters via full list of IDs (replaces M2M entirely).
        Client always sends complete desired list:
          - Initial: {"recruiter_ids": ["uuid1", "uuid2", "uuid3"]}
          - Add more: {"recruiter_ids": ["uuid1", "uuid2", "uuid3", "uuid4", "uuid5"]}
          - Unassign (e.g. remove uuid4): {"recruiter_ids": ["uuid1", "uuid2", "uuid3", "uuid5"]}
        Validates all are valid RECRUITER in same org. Uses .set() + audit logging.
        """
        job = self.get_object()
        recruiter_ids = request.data.get('recruiter_ids')

        if not isinstance(recruiter_ids, list):
            raise ValidationError({"error": "recruiter_ids must be a list"})

        # Normalize to strings (handles UUIDs from JSON)
        recruiter_ids = [str(rid).strip() for rid in recruiter_ids if rid]

        if not recruiter_ids:
            job.assigned_recruiters.clear()
            log_action(
                request.user, 'unassigned', 'Job', job.id,
                f"Unassigned all recruiters from job '{job.title}'"
            )
            return Response({"status": "updated", "assigned_recruiters": []})

        # Validate all provided IDs exist + are recruiters in org
        recruiters_qs = User.objects.filter(
            id__in=recruiter_ids,
            role=UserRole.RECRUITER,
            organization=job.organization,
            is_active=True
        ).distinct()

        found_ids = {str(r.id) for r in recruiters_qs}
        provided_set = set(recruiter_ids)
        if found_ids != provided_set:
            invalid = list(provided_set - found_ids)
            raise ValidationError({
                "error": "Some recruiter IDs are invalid, inactive, or not in organization",
                "invalid_ids": invalid
            })

        old_recruiters = set(job.assigned_recruiters.all())
        job.assigned_recruiters.set(recruiters_qs)
        new_recruiters = set(recruiters_qs) - old_recruiters
        if new_recruiters:
            self._notify_new_recruiters(job, new_recruiters)

        log_action(
            request.user, 'updated', 'Job', job.id,
            f"Set {len(recruiters_qs)} assigned recruiters on job '{job.title}' (IDs: {', '.join(str(i) for i in recruiter_ids)})"
        )

        recruiter_data = UserBriefSerializer(recruiters_qs, many=True).data
        return Response({
            "status": "updated",
            "assigned_recruiters": recruiter_data
        })

    @action(detail=True, methods=['get'], url_path='pipeline')
    def pipeline(self, request, pk=None):
        """
        Returns all applications for this job grouped by their status (stage).
        """
        job = self.get_object()
        from django.db.models import Q
        from candidates.models import Application, CandidateStatus, ManagerReviewStatus
        
        allowed_stages = [
            CandidateStatus.SENT_TO_CLIENT,
            CandidateStatus.INTERVIEW_ALIGN,
            CandidateStatus.SELECT,
            CandidateStatus.OFFERED,
            CandidateStatus.JOINED,
            CandidateStatus.ON_HOLD,
            CandidateStatus.REJECTED,
            CandidateStatus.BACKOUT,
            CandidateStatus.DUPLICATE,
        ]
        
        apps = Application.objects.filter(
            Q(status__in=allowed_stages) | Q(
                status=CandidateStatus.SCREENING,
                manager_review_status=ManagerReviewStatus.ACCEPTED
            ),
            job=job,
            is_deleted=False,
        ).select_related('candidate', 'interview_schedule')
        
        pipeline_data = {
            stage: [] for stage in allowed_stages
        }
        
        from candidates.serializers import InterviewScheduleSerializer
        
        for app in apps:
            interview_schedule_data = None
            if hasattr(app, 'interview_schedule'):
                interview_schedule_data = InterviewScheduleSerializer(app.interview_schedule).data

            target_stage = CandidateStatus.SENT_TO_CLIENT if app.status == CandidateStatus.SCREENING else app.status

            app_data = {
                "application_id": str(app.id),
                "candidate_id": str(app.candidate.id),
                "candidate_name": app.candidate.candidate_name,
                "current_company": app.candidate.current_company,
                "experience": app.candidate.experience,
                "current_ctc": str(app.current_ctc) if app.current_ctc else "",
                "expected_ctc": str(app.expected_ctc) if app.expected_ctc else "",
                "notice_period": app.notice_period,
                "notes": app.manager_review_notes or app.feedback or app.reason_for_change,
                "status": target_stage,
                "interview_schedule": interview_schedule_data
            }
            
            pipeline_data[target_stage].append(app_data)
                
        job_data = JobDetailSerializer(job, context={'request': request}).data
        return Response({
            "job": job_data,
            "pipeline": pipeline_data
        })
