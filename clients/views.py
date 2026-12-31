from rest_framework import viewsets, permissions, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.exceptions import ValidationError, NotFound
from rest_framework.parsers import JSONParser, MultiPartParser, FormParser
from django.utils import timezone
from django_filters.rest_framework import DjangoFilterBackend
from rest_framework.filters import SearchFilter, OrderingFilter

from clients.models import Client, POC, ClientDocument, ClientStatus, TeamMemberTrackerFormat
from clients.serializers import ClientListSerializer, ClientDetailSerializer, POCSerializer, ClientDocumentSerializer, TeamMemberTrackerFormatSerializer
from clients.filters import ClientFilterSet
from common.permissions import IsAdminOrManager, IsAdmin
from accounts.models import UserRole
from audit.utils import log_action
from candidates.models import Application

class ClientViewSet(viewsets.ModelViewSet):
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_class = ClientFilterSet
    search_fields   = ['company_name', 'city']
    ordering_fields = ['company_name', 'created_at', 'updated_at', 'agreement_date']
    ordering        = ['-created_at']
    parser_classes  = [JSONParser, MultiPartParser, FormParser]

    def get_serializer_class(self):
        if self.action == 'list':
            return ClientListSerializer
        return ClientDetailSerializer

    def create(self, request, *args, **kwargs):
        import json
        team_members_data = request.data.get('team_members')
        
        if team_members_data:
            try:
                team_members = json.loads(team_members_data) if isinstance(team_members_data, str) else team_members_data
            except Exception:
                return Response({"error": "Invalid format for team_members"}, status=status.HTTP_400_BAD_REQUEST)
                
            if not isinstance(team_members, list) or not team_members:
                return Response({"error": "team_members must be a non-empty list"}, status=status.HTTP_400_BAD_REQUEST)
                
            responses = []
            
            # Use the first team member to validate and extract columns from the file
            first_tm = team_members[0]
            
            # QueryDict is immutable, so we must make a mutable copy to override team_member_id
            data = request.data.copy()
            data['team_member_id'] = first_tm
            
            serializer = self.get_serializer(data=data)
            serializer.is_valid(raise_exception=True)
            
            validated_data = serializer.validated_data
            
            # Save the first one using perform_create which also logs the action
            self.perform_create(serializer)
            responses.append(serializer.data)
            
            # For the remaining team members, use the extracted validated_data (so we don't parse the file again)
            client = validated_data.get('client')
            columns = validated_data.get('columns', [])
            header_color = validated_data.get('header_color')
            text_color = validated_data.get('text_color')
            
            for tm_id in team_members[1:]:
                tracker, created = TeamMemberTrackerFormat.objects.update_or_create(
                    client=client,
                    team_member_id=tm_id,
                    organization=self.request.user.organization,
                    defaults={
                        'columns': columns,
                        'header_color': header_color,
                        'text_color': text_color,
                        'created_by': self.request.user,
                        'is_deleted': False,
                        'deleted_at': None
                    }
                )
                from clients.models import log_action
                action_str = 'created' if created else 'updated'
                log_action(self.request.user, action_str, 'TeamMemberTrackerFormat', tracker.id, f"{action_str.capitalize()} tracker format for team member {tracker.team_member_id}")
                responses.append(self.get_serializer(tracker).data)
                
            return Response(responses[0] if len(responses) == 1 else responses, status=status.HTTP_201_CREATED)
            
        return super().create(request, *args, **kwargs)

    def get_queryset(self):
        user = self.request.user
        qs = Client.objects.filter(
            is_deleted=False,
            organization=user.organization
        ).select_related('created_by')

        # Prefetch for detail view to optimize pocs/documents/stats (avoids N+1)
        if self.action in ('retrieve', 'change_status', 'add_poc', 'manage_poc', 'upload_document', 'delete_document'):
            qs = qs.prefetch_related('pocs', 'documents', 'jobs')

        if user.role in (UserRole.ADMIN, UserRole.MANAGER):
            return qs
        elif user.role == UserRole.RECRUITER:
            return qs.filter(
                jobs__is_deleted=False,
                jobs__assigned_recruiters=user
            ).distinct()
        return Client.objects.none()

    def get_permissions(self):
        if self.action in ['list', 'retrieve', 'general_dropdown', 'stats_details']:
            return [permissions.IsAuthenticated()]
        # Mutating actions (create, update, pocs, documents, status) restricted to admin/manager
        return [IsAdminOrManager()]

    def perform_create(self, serializer):
        client = serializer.save(created_by=self.request.user, organization=self.request.user.organization)
        log_action(self.request.user, 'created', 'Client', client.id, f"Created client '{client.company_name}'")

    def perform_update(self, serializer):
        client = serializer.save()
        log_action(self.request.user, 'updated', 'Client', client.id, f"Updated client '{client.company_name}'")

    def perform_destroy(self, instance):
        instance.is_deleted = True
        instance.deleted_at = timezone.now()
        instance.save()
        log_action(
            self.request.user, 'deleted', 'Client', instance.id,
            f"Deleted client '{instance.company_name}'"
        )

    @action(detail=False, methods=['delete'], url_path='bulk-delete')
    def bulk_delete(self, request):
        """Bulk soft-delete clients."""
        client_ids = request.data.get('client_ids', [])
        if not isinstance(client_ids, list) or not client_ids:
            return Response({"error": "client_ids must be a non-empty list."}, status=status.HTTP_400_BAD_REQUEST)

        clients = Client.objects.filter(
            id__in=client_ids,
            organization=self.request.user.organization,
            is_deleted=False
        )
        
        count = clients.count()
        if count == 0:
            return Response({"error": "No valid clients found to delete."}, status=status.HTTP_404_NOT_FOUND)

        # Update database
        clients.update(is_deleted=True, deleted_at=timezone.now())
        
        # Log action
        log_action(
            self.request.user, 'deleted', 'Client', None,
            f"Bulk deleted {count} clients"
        )

        return Response({"message": f"Successfully deleted {count} clients."}, status=status.HTTP_200_OK)

    @action(detail=True, methods=['patch'], url_path='status')
    def change_status(self, request, pk=None):
        """Update client status (active/inactive/on-hold). Mirrors Job change_status.
        Takes full status in body. Logs action. Uses normalized errors.
        """
        client = self.get_object()
        status_val = request.data.get('status')
        if status_val in dict(ClientStatus.choices):
            client.status = status_val
            client.save()
            log_action(
                self.request.user, 'updated', 'Client', client.id,
                f"Status changed to {status_val} for client '{client.company_name}'"
            )
            return Response({'status': client.status})
        raise ValidationError({"error": "Invalid status"})

    @action(detail=True, methods=['post'], url_path='pocs')
    def add_poc(self, request, pk=None):
        """Add POC to client. Body takes all POC fields (name, email, poc_type, etc.).
        Returns full serializer data on success. Uses ValidationError for errors.
        """
        client = self.get_object()
        serializer = POCSerializer(data=request.data)
        if serializer.is_valid():
            poc = serializer.save(client=client, organization=client.organization)
            log_action(self.request.user, 'created', 'POC', poc.id, f"Added POC for client '{client.company_name}'")
            return Response(serializer.data, status=201)
        raise ValidationError(serializer.errors)

    @action(detail=True, methods=['patch', 'delete'], url_path=r'pocs/(?P<poc_id>[^/.]+)')
    def manage_poc(self, request, pk=None, poc_id=None):
        """Manage (update or soft-delete) a specific POC.
        PATCH body can contain any updatable POC fields.
        Full list semantics not used (single POC); errors normalized via handler.
        """
        client = self.get_object()
        try:
            poc = POC.objects.get(id=poc_id, client=client, is_deleted=False)
        except POC.DoesNotExist:
            raise NotFound({"error": "POC not found"})

        if request.method == 'PATCH':
            serializer = POCSerializer(poc, data=request.data, partial=True)
            if serializer.is_valid():
                serializer.save()
                log_action(self.request.user, 'updated', 'POC', poc.id, f"Updated POC for client '{client.company_name}'")
                return Response(serializer.data)
            raise ValidationError(serializer.errors)
        elif request.method == 'DELETE':
            poc.is_deleted = True
            poc.deleted_at = timezone.now()
            poc.save()
            log_action(self.request.user, 'deleted', 'POC', poc.id, f"Deleted POC for client '{client.company_name}'")
            return Response(status=204)

    @action(detail=True, methods=['post'], url_path='documents', parser_classes=[MultiPartParser, FormParser])
    def upload_document(self, request, pk=None):
        """Upload document for client (multipart/form-data with 'file').
        Auto-sets file_name from uploaded file if not provided in body.
        Returns serialized doc (201). Consistent ValidationError handling.
        """
        client = self.get_object()
        data = request.data.copy()
        if 'file' in request.FILES and not data.get('file_name'):
            data['file_name'] = request.FILES['file'].name

        serializer = ClientDocumentSerializer(data=data)
        if serializer.is_valid():
            doc = serializer.save(client=client, organization=client.organization)
            log_action(self.request.user, 'created', 'ClientDocument', doc.id, f"Uploaded document for client '{client.company_name}'")
            return Response(serializer.data, status=201)
        raise ValidationError(serializer.errors)

    @action(detail=True, methods=['delete'], url_path=r'documents/(?P<doc_id>[^/.]+)')
    def delete_document(self, request, pk=None, doc_id=None):
        """Soft-delete a client document.
        """
        client = self.get_object()
        try:
            doc = ClientDocument.objects.get(id=doc_id, client=client, is_deleted=False)
            doc.is_deleted = True
            doc.deleted_at = timezone.now()
            doc.save()
            log_action(self.request.user, 'deleted', 'ClientDocument', doc.id, f"Deleted document for client '{client.company_name}'")
            return Response(status=status.HTTP_204_NO_CONTENT)
        except ClientDocument.DoesNotExist:
            return Response({"error": "Document not found"}, status=status.HTTP_404_NOT_FOUND)

    @action(detail=True, methods=['get'], url_path='stats-details')
    def stats_details(self, request, pk=None):
        """
        GET /api/v1/clients/<id>/stats-details/?type=open_jobs|candidates_submitted|hired
        Returns client stats counts along with the exact attached details for:
          - open_jobs
          - candidates_submitted (status='sent-to-client')
          - hired_candidates (status='hired')
        Optional ?type= filters to return only that section (stats summary is always included).
        """
        client = self.get_object()
        section_type = (request.query_params.get('type') or '').strip().lower()
        valid_types = {'', 'open_jobs', 'candidates_submitted', 'hired'}
        if section_type not in valid_types:
            return Response(
                {"error": "Invalid type. Must be one of: open_jobs, candidates_submitted, hired."},
                status=status.HTTP_400_BAD_REQUEST
            )

        open_jobs_qs = (
            client.jobs.filter(is_deleted=False, status='open')
            .select_related('hiring_manager')
            .order_by('-created_at')
        )
        submitted_apps_qs = (
            Application.objects.filter(
                job__client=client,
                job__is_deleted=False,
                is_deleted=False,
                status='sent-to-client',
            )
            .select_related('candidate', 'job', 'current_stage')
            .order_by('-created_at')
        )
        hired_apps_qs = (
            Application.objects.filter(
                job__client=client,
                job__is_deleted=False,
                is_deleted=False,
                status__in=['hired', 'joined'],
            )
            .select_related('candidate', 'job', 'current_stage')
            .order_by('-created_at')
        )

        def serialize_job(j):
            hm = j.hiring_manager
            return {
                "id": str(j.id),
                "code": j.code,
                "title": j.title,
                "status": j.status,
                "priority": j.priority,
                "location": j.location,
                "job_mode": j.job_mode,
                "job_type": j.job_type,
                "openings": getattr(j, 'openings', None),
                "target_closing_date": j.target_closing_date.isoformat() if j.target_closing_date else None,
                "created_at": j.created_at.isoformat() if j.created_at else None,
                "hiring_manager": {
                    "id": str(hm.id),
                    "name": hm.name,
                    "email": hm.email,
                } if hm else None,
            }

        def serialize_app(a):
            c = a.candidate
            return {
                "application_id": str(a.id),
                "candidate_id": str(c.id),
                "candidate_name": c.candidate_name,
                "email": c.email,
                "contact": c.contact,
                "current_profile": c.current_profile,
                "current_company": c.current_company,
                "experience": c.experience,
                "current_location": c.current_location,
                "current_ctc": a.current_ctc or c.current_ctc or "",
                "expected_ctc": a.expected_ctc or c.expected_ctc or "",
                "notice_period": a.notice_period or c.notice_period or "",
                "status": a.status,
                "stage_name": a.current_stage.name if a.current_stage else None,
                "job_id": str(a.job.id) if a.job else None,
                "job_title": a.job.title if a.job else None,
                "share_date": a.share_date.isoformat() if a.share_date else None,
                "created_at": a.created_at.isoformat() if a.created_at else None,
            }

        open_jobs_list = [serialize_job(j) for j in open_jobs_qs] if section_type in ('', 'open_jobs') else None
        submitted_list = [serialize_app(a) for a in submitted_apps_qs] if section_type in ('', 'candidates_submitted') else None
        hired_list = [serialize_app(a) for a in hired_apps_qs] if section_type in ('', 'hired') else None

        payload = {
            "client_id": str(client.id),
            "company_name": client.company_name,
            "stats": {
                "open_jobs": len(open_jobs_list) if open_jobs_list is not None else open_jobs_qs.count(),
                "candidates_submitted": len(submitted_list) if submitted_list is not None else submitted_apps_qs.count(),
                "hired_count": len(hired_list) if hired_list is not None else hired_apps_qs.count(),
            },
        }
        if open_jobs_list is not None:
            payload["open_jobs"] = open_jobs_list
        if submitted_list is not None:
            payload["candidates_submitted"] = submitted_list
        if hired_list is not None:
            payload["hired_candidates"] = hired_list

        return Response(payload, status=status.HTTP_200_OK)

    @action(detail=False, methods=['get'], url_path='general-dropdown')
    def general_dropdown(self, request):
        """
        Returns a simplified list of clients and their team members for dropdowns.
        """
        clients = self.get_queryset()
        data = []
        for client in clients:
            data.append({
                "client": {
                    "client_id": str(client.id),
                    "name": client.company_name,
                    "email": client.email
                },
                "team_members": client.team_members if isinstance(client.team_members, list) else []
            })
        return Response({"clients_details": data}, status=status.HTTP_200_OK)

class TeamMemberTrackerFormatViewSet(viewsets.ModelViewSet):
    """
    CRUD for Tracker Formats specific to a client team member.
    Filter by ?client=<client_id>&team_member_id=<uuid>
    """
    serializer_class = TeamMemberTrackerFormatSerializer
    permission_classes = [permissions.IsAuthenticated]

    def create(self, request, *args, **kwargs):
        import json
        team_members_data = request.data.get('team_members')
        
        if team_members_data:
            try:
                team_members = json.loads(team_members_data) if isinstance(team_members_data, str) else team_members_data
            except Exception:
                return Response({"error": "Invalid format for team_members"}, status=status.HTTP_400_BAD_REQUEST)
                
            if not isinstance(team_members, list) or not team_members:
                return Response({"error": "team_members must be a non-empty list"}, status=status.HTTP_400_BAD_REQUEST)
                
            responses = []
            
            # Use the first team member to validate and extract columns from the file
            first_tm = team_members[0]
            
            # QueryDict is immutable, so we must make a mutable copy to override team_member_id
            data = request.data.copy()
            data['team_member_id'] = first_tm
            
            serializer = self.get_serializer(data=data)
            serializer.is_valid(raise_exception=True)
            
            validated_data = serializer.validated_data
            
            # Save the first one using perform_create which also logs the action
            self.perform_create(serializer)
            responses.append(serializer.data)
            
            # For the remaining team members, use the extracted validated_data (so we don't parse the file again)
            client = validated_data.get('client')
            columns = validated_data.get('columns', [])
            header_color = validated_data.get('header_color')
            text_color = validated_data.get('text_color')
            
            for tm_id in team_members[1:]:
                tracker, created = TeamMemberTrackerFormat.objects.update_or_create(
                    client=client,
                    team_member_id=tm_id,
                    organization=self.request.user.organization,
                    defaults={
                        'columns': columns,
                        'header_color': header_color,
                        'text_color': text_color,
                        'created_by': self.request.user,
                        'is_deleted': False,
                        'deleted_at': None
                    }
                )
                from clients.models import log_action
                action_str = 'created' if created else 'updated'
                log_action(self.request.user, action_str, 'TeamMemberTrackerFormat', tracker.id, f"{action_str.capitalize()} tracker format for team member {tracker.team_member_id}")
                responses.append(self.get_serializer(tracker).data)
                
            return Response(responses[0] if len(responses) == 1 else responses, status=status.HTTP_201_CREATED)
            
        return super().create(request, *args, **kwargs)

    def get_queryset(self):
        qs = TeamMemberTrackerFormat.objects.filter(
            organization=self.request.user.organization,
            is_deleted=False
        )
        client_id = self.request.query_params.get('client')
        team_member_id = self.request.query_params.get('team_member_id')
        
        if client_id:
            qs = qs.filter(client_id=client_id)
        if team_member_id:
            qs = qs.filter(team_member_id=team_member_id)
            
        return qs

    def perform_create(self, serializer):
        tracker = serializer.save(organization=self.request.user.organization, created_by=self.request.user)
        log_action(self.request.user, 'created', 'TeamMemberTrackerFormat', tracker.id, f"Created tracker format for team member {tracker.team_member_id}")

    def perform_update(self, serializer):
        tracker = serializer.save()
        log_action(self.request.user, 'updated', 'TeamMemberTrackerFormat', tracker.id, f"Updated tracker format for team member {tracker.team_member_id}")

    def perform_destroy(self, instance):
        instance.is_deleted = True
        instance.save()
        log_action(self.request.user, 'deleted', 'TeamMemberTrackerFormat', instance.id, f"Deleted tracker format for team member {instance.team_member_id}")

    @action(detail=True, methods=['get'], url_path='export-template')
    def export_template(self, request, pk=None):
        tracker = self.get_object()
        columns = tracker.columns
        if not columns:
            return Response({"error": "No columns defined for this tracker format."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            from django.http import HttpResponse
            import io
            import openpyxl
            from openpyxl.styles import PatternFill, Font

            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Template"

            for col_num, column_title in enumerate(columns, 1):
                cell = ws.cell(row=1, column=col_num, value=column_title)
                
                if tracker.header_color:
                    bg_color = tracker.header_color.lstrip('#')
                    if len(bg_color) == 6:
                        bg_color = f"FF{bg_color}" # openpyxl uses aRGB
                    elif len(bg_color) != 8:
                        bg_color = None
                    if bg_color:
                        cell.fill = PatternFill(start_color=bg_color, end_color=bg_color, fill_type='solid')
                        
                if tracker.text_color:
                    fg_color = tracker.text_color.lstrip('#')
                    if len(fg_color) == 6:
                        fg_color = f"FF{fg_color}"
                    elif len(fg_color) != 8:
                        fg_color = None
                    if fg_color:
                        cell.font = Font(color=fg_color, bold=True)
                else:
                    cell.font = Font(bold=True)

            output = io.BytesIO()
            wb.save(output)
            output.seek(0)

            response = HttpResponse(
                output.read(),
                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            )
            response['Content-Disposition'] = f'attachment; filename="tracker_template_{tracker.client.company_name.replace(" ", "_")}.xlsx"'
            
            return response
        except Exception as e:
            return Response({"error": f"Failed to generate Excel template: {str(e)}"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @action(detail=False, methods=['post'], url_path='preview')
    def preview(self, request):
        """
        Expects:
        {
          "application_ids": ["id1", "id2"]
        }
        Returns the data for the requested applications formatted according to the saved tracker format.
        """
        app_ids = request.data.get('application_ids', [])

        if not app_ids:
            return Response({"error": "application_ids are required."}, status=status.HTTP_400_BAD_REQUEST)

        # Get applications
        apps = Application.objects.filter(id__in=app_ids, is_deleted=False).select_related('job', 'candidate')
        if not apps.exists():
            return Response({"error": "No valid applications found."}, status=status.HTTP_404_NOT_FOUND)
            
        first_app = apps.first()
        client_id = first_app.job.client_id
        team_member_id = first_app.job.team_member_id
        
        if not client_id:
            return Response({"error": "The job associated with these applications does not have a client assigned."}, status=status.HTTP_400_BAD_REQUEST)

        # Get team member details for tracker_receiver
        tracker_receiver = None
        if team_member_id and first_app.job.client and isinstance(first_app.job.client.team_members, list):
            for tm in first_app.job.client.team_members:
                if isinstance(tm, dict) and str(tm.get('id')) == str(team_member_id):
                    tracker_receiver = {
                        "id": tm.get('id'),
                        "name": tm.get('name'),
                        "email": tm.get('email'),
                        "phone_number": tm.get('phone_number')
                    }
                    break

        # Get the format
        try:
            if team_member_id:
                tracker_format = TeamMemberTrackerFormat.objects.get(
                    client_id=client_id, 
                    team_member_id=team_member_id, 
                    is_deleted=False
                )
            else:
                # If no team member is assigned, fallback to the client's first available tracker format
                tracker_format = TeamMemberTrackerFormat.objects.filter(
                    client_id=client_id, 
                    is_deleted=False
                ).first()
                if not tracker_format:
                    raise TeamMemberTrackerFormat.DoesNotExist
                    
            columns = tracker_format.columns
        except TeamMemberTrackerFormat.DoesNotExist:
            return Response({"error": "Tracker format not found for this client/team member, please create a tracker format first."}, status=status.HTTP_404_NOT_FOUND)
        
        tracker_preview = []
        for app in apps:
            candidate = app.candidate
            row = {
                "application_id": str(app.id)
            }
            for col in columns:
                col_norm = col.strip().lower().replace(' ', '_')
                
                if col_norm in ['candidate_name', 'name', 'candidate', 'name_of_candidate']:
                    row[col] = candidate.candidate_name
                elif col_norm in ['email', 'candidate_email_id', 'candidate_email', 'email_id', 'e-mail_id', 'e-mail']:
                    row[col] = candidate.email
                elif col_norm in ['phone', 'contact', 'contacts', 'mobile_no.', 'mobile_no', 'mobile_number', 'mobile', 'contact_no.', 'contact_no']:
                    row[col] = candidate.contact
                elif col_norm in ['total_experience', 'experience', 'total_exp', 'exp', 'total_years_of_exp', 'total_years_of_experience']:
                    row[col] = candidate.experience if candidate.experience else ""
                elif col_norm in ['current_company', 'company', 'organization']:
                    row[col] = candidate.current_company
                elif col_norm in ['current_designation', 'current_profile', 'designation', 'role', 'c._designation', 'c_designation']:
                    row[col] = candidate.current_profile
                elif col_norm in ['current_ctc', 'ctc', 'cctc']:
                    val = app.current_ctc if app.current_ctc else candidate.current_ctc
                    row[col] = str(val) if val else ""
                elif col_norm in ['expected_ctc', 'ectc']:
                    val = app.expected_ctc if app.expected_ctc else candidate.expected_ctc
                    row[col] = str(val) if val else ""
                elif col_norm == 'notice_period':
                    row[col] = app.notice_period if app.notice_period else candidate.notice_period
                elif col_norm in ['current_location', 'address', 'location']:
                    row[col] = candidate.current_location
                elif col_norm == 'preferred_location':
                    row[col] = app.preferred_location if app.preferred_location else candidate.preferred_location
                elif col_norm == 'hike':
                    val = app.hike if app.hike else candidate.hike
                    row[col] = val if val else ""
                elif col_norm in ['position_applied_for', 'position', 'job_title']:
                    row[col] = app.job.title if app.job else ""
                elif col_norm == 'skills':
                    row[col] = ", ".join(candidate.skills) if isinstance(candidate.skills, list) else candidate.skills
                elif col_norm == 'education':
                    row[col] = ", ".join([e.get('degree', '') if isinstance(e, dict) else str(e) for e in candidate.education]) if isinstance(candidate.education, list) else candidate.education
                else:
                    custom_fields = app.tracker_custom_fields if isinstance(app.tracker_custom_fields, dict) else {}
                    row[col] = custom_fields.get(col, custom_fields.get(col_norm, ""))
                
                # Replace 'Not specified' with blank
                if isinstance(row.get(col), str) and row.get(col).strip().lower() == "not specified":
                    row[col] = ""
                    
            tracker_preview.append(row)

        return Response({
            "tracker_preview": tracker_preview, 
            "columns": columns,
            "tracker_receiver": tracker_receiver
        }, status=status.HTTP_200_OK)

    @action(detail=False, methods=['patch'], url_path='preview-update')
    def preview_update(self, request):
        """
        Expects:
        {
            "updates": [
                {
                    "application_id": "uuid1",
                    "candidate_name": "New Name",
                    "current_ctc": "1500000"
                }
            ]
        }
        Updates the Candidate and Application records permanently.
        """
        updates = request.data.get('tracker_update', [])
        
        if not isinstance(updates, list):
            return Response({"error": "tracker_update must be a list of objects."}, status=status.HTTP_400_BAD_REQUEST)

        updated_count = 0
        new_columns = set()
        
        for item in updates:
            app_id = item.get('application_id')
            if not app_id:
                continue

            try:
                app = Application.objects.get(id=app_id, is_deleted=False)
                candidate = app.candidate
                
                app_modified = False
                cand_modified = False

                standard_keys = {
                    'application_id', 'candidate_name', 'name', 'email', 'phone', 'contact', 'contacts', 
                    'total_experience', 'experience', 'total_exp', 'current_company', 
                    'current_designation', 'current_profile', 'designation', 'role', 'current_ctc', 'ctc', 'cctc', 
                    'expected_ctc', 'ectc', 'notice_period', 
                    'current_location', 'address', 'location', 'preferred_location', 'hike', 'skills', 'education'
                }
                
                normalized_item = {k.strip().lower().replace(' ', '_'): v for k, v in item.items()}

                # Handle all dynamic fields
                if not isinstance(app.tracker_custom_fields, dict):
                    app.tracker_custom_fields = {}
                    
                for key, val in item.items():
                    key_norm = key.strip().lower().replace(' ', '_')
                    if key_norm not in standard_keys:
                        app.tracker_custom_fields[key] = val
                        app_modified = True
                        new_columns.add(key)

                # Application fields
                if 'current_ctc' in normalized_item or 'ctc' in normalized_item or 'cctc' in normalized_item:
                    ctc_val = normalized_item.get('current_ctc') or normalized_item.get('ctc') or normalized_item.get('cctc')
                    if ctc_val is not None:
                        app.current_ctc = str(ctc_val).strip()
                        app_modified = True
                if 'expected_ctc' in normalized_item or 'ectc' in normalized_item:
                    val = normalized_item.get('expected_ctc') or normalized_item.get('ectc')
                    if val is not None:
                        app.expected_ctc = str(val).strip()
                        app_modified = True
                if 'hike' in normalized_item and hasattr(app, 'hike'):
                    app.hike = normalized_item['hike']
                    app_modified = True
                if 'notice_period' in normalized_item:
                    app.notice_period = normalized_item['notice_period']
                    app_modified = True

                # Candidate fields
                if 'candidate_name' in normalized_item or 'name' in normalized_item:
                    candidate.candidate_name = normalized_item.get('candidate_name') or normalized_item.get('name')
                    cand_modified = True
                if 'email' in normalized_item:
                    candidate.email = normalized_item['email']
                    cand_modified = True
                if 'phone' in normalized_item or 'contact' in normalized_item or 'contacts' in normalized_item or 'contact_no.' in normalized_item or 'contact_no' in normalized_item:
                    candidate.contact = normalized_item.get('phone') or normalized_item.get('contact') or normalized_item.get('contacts') or normalized_item.get('contact_no.') or normalized_item.get('contact_no')
                    cand_modified = True
                if 'total_experience' in normalized_item or 'experience' in normalized_item or 'total_exp' in normalized_item:
                    candidate.experience = normalized_item.get('total_experience') or normalized_item.get('experience') or normalized_item.get('total_exp')
                    cand_modified = True
                if 'current_company' in normalized_item:
                    candidate.current_company = normalized_item['current_company']
                    cand_modified = True
                if 'current_designation' in normalized_item or 'current_profile' in normalized_item or 'designation' in normalized_item or 'role' in normalized_item:
                    candidate.current_profile = normalized_item.get('current_designation') or normalized_item.get('current_profile') or normalized_item.get('designation') or normalized_item.get('role')
                    cand_modified = True
                if 'current_location' in normalized_item or 'address' in normalized_item or 'location' in normalized_item:
                    candidate.current_location = normalized_item.get('current_location') or normalized_item.get('address') or normalized_item.get('location')
                    cand_modified = True
                if 'preferred_location' in normalized_item:
                    candidate.preferred_location = normalized_item['preferred_location']
                    cand_modified = True
                if 'skills' in normalized_item:
                    # Depending on how skills are stored, simple split if it's a string
                    skills_val = normalized_item['skills']
                    if isinstance(skills_val, str):
                        candidate.skills = [s.strip() for s in skills_val.split(',') if s.strip()]
                    elif isinstance(skills_val, list):
                        candidate.skills = skills_val
                    cand_modified = True
                if 'education' in normalized_item:
                    candidate.education = normalized_item['education']
                    cand_modified = True

                if app_modified:
                    app.save()
                if cand_modified:
                    candidate.save()
                
                if app_modified or cand_modified:
                    updated_count += 1
            except Application.DoesNotExist:
                continue

        # Auto-sync columns to exactly match the keys sent in the payload
        if updates:
            first_item = updates[0]
            if first_item.get('application_id'):
                try:
                    first_app = Application.objects.select_related('job').get(id=first_item['application_id'])
                    client_id = first_app.job.client_id
                    team_member_id = first_app.job.team_member_id
                    
                    if client_id and team_member_id:
                        tracker_format = TeamMemberTrackerFormat.objects.get(
                            client_id=client_id,
                            team_member_id=team_member_id,
                            is_deleted=False
                        )
                        # Exact columns from frontend
                        desired_columns = [k for k in first_item.keys() if k != 'application_id']
                        
                        if tracker_format.columns != desired_columns:
                            tracker_format.columns = desired_columns
                            tracker_format.save()
                except (Application.DoesNotExist, TeamMemberTrackerFormat.DoesNotExist):
                    pass

        return Response({"message": f"Successfully updated {updated_count} applications."}, status=status.HTTP_200_OK)