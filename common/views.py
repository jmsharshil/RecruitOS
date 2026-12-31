from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated

from clients.views_export import CLIENT_EXPORT_HEADERS, CLIENT_IMPORT_REQUIRED
from jobs.views_export import JOB_EXPORT_HEADERS, JOB_IMPORT_REQUIRED
from candidates.views_export import CANDIDATE_EXPORT_HEADERS, CANDIDATE_IMPORT_REQUIRED


class ExportFormatsView(APIView):
    """
    GET /api/v1/export-formats/
    Returns available export formats, headers, required fields for import,
    and template/download URLs for Client, Job, and Candidate.
    Useful for frontend to dynamically show export options and download templates.
    Supports CSV and XLSX formats (XLSX via future extension of utils).
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        data = {
            "client": {
                "name": "Client",
                "formats": ["csv", "xlsx"],
                "export_headers": CLIENT_EXPORT_HEADERS,
                "import_required": CLIENT_IMPORT_REQUIRED,
                "export_url": "/api/v1/clients/export/",
                "import_url": "/api/v1/clients/import/",
                "template_url": "/api/v1/clients/export/?template=1",
                "description": "Export clients with full details. Template for bulk import."
            },
            "job": {
                "name": "Job",
                "formats": ["csv", "xlsx"],
                "export_headers": JOB_EXPORT_HEADERS,
                "import_required": JOB_IMPORT_REQUIRED,
                "export_url": "/api/v1/jobs/export/",
                "import_url": "/api/v1/jobs/import/",
                "template_url": "/api/v1/jobs/export/?template=1",
                "description": "Export jobs with skills, budget, client info. Admin/Manager only."
            },
            "candidate": {
                "name": "Candidate",
                "formats": ["csv", "xlsx"],
                "export_headers": CANDIDATE_EXPORT_HEADERS,
                "import_required": CANDIDATE_IMPORT_REQUIRED,
                "export_url": "/api/v1/candidates/export/",
                "import_url": "/api/v1/candidates/import/",
                "template_url": "/api/v1/candidates/export/?template=1",
                "description": "Export candidates (incl. talent pool). Supports job-specific filters."
            }
        }
        return Response(data)


class EmailSuggestionsView(APIView):
    """
    GET /api/v1/email-suggestions/?q=<search>&page=1&page_size=50
    Dynamically returns paginated, deduplicated email suggestions for To/CC autocomplete from:
      - Organization Users (Admin, Manager, Recruiter)
      - Clients & Client Team Members
      - Client POCs
      - Previously sent EmailLog recipients (so any newly used email auto-suggests going forward)
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        import logging
        import math
        logger = logging.getLogger(__name__)

        q = (request.query_params.get('q') or '').strip().lower()
        page_raw = request.query_params.get('page', '1')
        page_size_raw = request.query_params.get('page_size', request.query_params.get('limit', '50'))

        try:
            page = int(page_raw)
            if page < 1:
                raise ValueError
        except (ValueError, TypeError):
            return Response({"error": "page must be a positive integer (>= 1)."}, status=400)

        try:
            page_size = int(page_size_raw)
            if page_size < 1:
                raise ValueError
            page_size = min(page_size, 200)
        except (ValueError, TypeError):
            return Response({"error": "page_size must be a positive integer."}, status=400)

        org = request.user.organization
        seen = {}  # email_lower -> {"email": ..., "name": ..., "source": ...}

        def add_entry(email_val, name_val, source):
            if not email_val or not isinstance(email_val, str):
                return
            email_clean = email_val.strip()
            if not email_clean or '@' not in email_clean:
                return
            key = email_clean.lower()
            name_clean = (name_val or '').strip() if isinstance(name_val, str) else ''
            if q and (q not in key and q not in name_clean.lower()):
                return
            if key not in seen:
                seen[key] = {
                    "email": email_clean,
                    "name": name_clean,
                    "source": source,
                }
            elif not seen[key]["name"] and name_clean:
                seen[key]["name"] = name_clean

        try:
            from accounts.models import User
            from clients.models import Client, POC
            from notifications.models import EmailLog

            # 1. Organization Users
            for u in User.objects.filter(organization=org, is_active=True).only('email', 'name'):
                add_entry(u.email, u.name, 'user')

            # 2. Clients & Client Team Members
            for c in Client.objects.filter(organization=org, is_deleted=False).only('email', 'company_name', 'team_members'):
                add_entry(c.email, c.company_name, 'client')
                if isinstance(c.team_members, list):
                    for tm in c.team_members:
                        if isinstance(tm, dict) and tm.get('email'):
                            tm_name = tm.get('name') or ''
                            label = f"{tm_name} ({c.company_name})" if tm_name and c.company_name else (tm_name or c.company_name or '')
                            add_entry(tm.get('email'), label, 'team_member')

            # 3. Client POCs
            for poc in POC.objects.filter(organization=org, is_deleted=False).select_related('client').only('email', 'name', 'client__company_name'):
                comp = poc.client.company_name if poc.client else ''
                label = f"{poc.name} ({comp})" if poc.name and comp else (poc.name or comp or '')
                add_entry(poc.email, label, 'poc')

            # 4. EmailLog recipients & CC emails (auto-includes any newly typed/sent To & CC emails)
            for rec_email, cc_list in (
                EmailLog.objects.filter(organization=org)
                .values_list('recipient_email', 'cc_emails')
            ):
                if rec_email:
                    for part in str(rec_email).split(','):
                        add_entry(part, '', 'recent')
                if isinstance(cc_list, list):
                    for cc_item in cc_list:
                        for part in str(cc_item).split(','):
                            add_entry(part, '', 'recent')
                elif isinstance(cc_list, str) and cc_list.strip():
                    for part in cc_list.split(','):
                        add_entry(part, '', 'recent')

            all_results = sorted(seen.values(), key=lambda x: x['email'].lower())
            total_count = len(all_results)
            total_pages = math.ceil(total_count / page_size) if total_count else 1
            start = (page - 1) * page_size
            end = start + page_size
            page_results = all_results[start:end]

            return Response({
                "count": total_count,
                "page": page,
                "page_size": page_size,
                "total_pages": total_pages,
                "has_next": page < total_pages,
                "has_previous": page > 1,
                "results": page_results,
            }, status=200)
        except Exception as e:
            logger.exception(f"Failed to fetch email suggestions: {e}")
            return Response({"error": f"Failed to fetch email suggestions: {str(e)}"}, status=500)
