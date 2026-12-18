from django.test import TestCase
from rest_framework.test import APIClient
from tools.models import CustomTool, UserToolDeployment, SharedUserAsset
from core.authentication import ClerkUser


class ToolDetailAndMarketplaceTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.public_tool = CustomTool.objects.create(
            title="Invoice Processor",
            description="Process invoices and extract totals",
            tasks="- Read PDF invoice\n- Save summary",
            author_id="user_owner_1",
            is_public=True,
            form_schema={
                "type": "object",
                "properties": {"invoice_file": {"type": "file", "title": "Invoice"}},
                "required": ["invoice_file"],
            },
        )
        self.private_tool = CustomTool.objects.create(
            title="Internal Payroll Tool",
            description="Private payroll automation",
            tasks="- Calculate payroll",
            author_id="user_owner_1",
            is_public=False,
        )

    def test_public_tool_detail_accessible_without_auth(self):
        resp = self.client.get(f"/api/tools/detail/{self.public_tool.slug}/")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["title"], "Invoice Processor")
        self.assertEqual(data["slug"], self.public_tool.slug)
        self.assertIn("updated_at", data)
        self.assertNotIn("webhook_secret", data)

    def test_private_tool_hidden_from_anonymous(self):
        resp = self.client.get(f"/api/tools/detail/{self.private_tool.slug}/")
        self.assertEqual(resp.status_code, 404)

    def test_private_tool_accessible_by_owner(self):
        self.client.force_authenticate(user=ClerkUser(user_id="user_owner_1"))
        resp = self.client.get(f"/api/tools/detail/{self.private_tool.slug}/")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["title"], "Internal Payroll Tool")
        self.assertIn("webhook_secret", data)

    def test_marketplace_search_query_and_updated_at(self):
        resp = self.client.get("/api/tools/marketplace/?q=Invoice")
        self.assertEqual(resp.status_code, 200)
        items = resp.json()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["slug"], self.public_tool.slug)
        self.assertIn("updated_at", items[0])


class DeploymentSecurityAndConfigTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.tool = CustomTool.objects.create(
            title="Onboarding Sheet Tool",
            description="Write onboarding rows to Google Sheets and email user",
            author_id="user_deploy_1",
            is_public=True,
        )
        self.asset = SharedUserAsset.objects.create(
            user_id="user_deploy_1",
            google_file_or_folder_id="1AbCdEfGhIjKl",
            asset_name="Customers Sheet",
            mime_type="application/vnd.google-apps.spreadsheet",
            product_name="sheets",
            delegation_type="granular_picker",
            is_verified=True,
        )

    def test_deploy_hides_app_password_and_strips_drive_fields_from_config_data(self):
        resp = self.client.post(
            "/api/tools/deploy/",
            {
                "tool_id": self.tool.id,
                "user_id": "user_deploy_1",
                "email_service": "app_password",
                "google_email": "test@gmail.com",
                "google_app_password": "abcd efgh ijkl mnop",
                "drive_file_mode": "granular_picker",
                "shared_user_asset_id": self.asset.id,
                "config_data": {
                    "department": "Sales",
                    "file_products": ["drive_picker"],
                    "google_file_id": "1AbCdEfGhIjKl",
                    "google_file_name": "Customers Sheet",
                    "google_file_mime": "application/vnd.google-apps.spreadsheet",
                    "google_file_url": "https://docs.google.com/...",
                },
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 201)
        data = resp.json()

        self.assertNotIn("google_app_password", data)
        self.assertTrue(data["has_google_app_password"])
        self.assertEqual(data["config_data"].get("department"), "Sales")
        for forbidden in ("file_products", "google_file_id", "google_file_name", "google_file_mime", "google_file_url"):
            self.assertNotIn(forbidden, data["config_data"])
        self.assertEqual(len(data["shared_assets"]), 1)
        self.assertEqual(data["shared_assets"][0]["id"], self.asset.id)

        # GET /api/tools/deploy/ also excludes google_app_password
        get_resp = self.client.get("/api/tools/deploy/?user_id=user_deploy_1")
        self.assertEqual(get_resp.status_code, 200)
        self.assertNotIn("google_app_password", get_resp.json()[0])
        self.assertTrue(get_resp.json()[0]["has_google_app_password"])

        # PATCH without google_app_password preserves saved password
        dep_id = data["id"]
        patch_resp = self.client.patch(
            "/api/tools/deploy/",
            {
                "deployment_id": dep_id,
                "user_id": "user_deploy_1",
                "email_service": "app_password",
                "google_email": "test@gmail.com",
                "config_data": {"department": "Finance"},
            },
            format="json",
        )
        self.assertEqual(patch_resp.status_code, 200)
        dep_obj = UserToolDeployment.objects.get(pk=dep_id)
        self.assertEqual(dep_obj.google_app_password, "abcd efgh ijkl mnop")
        self.assertEqual(dep_obj.config_data.get("department"), "Finance")
        self.assertNotIn("google_app_password", patch_resp.json())
