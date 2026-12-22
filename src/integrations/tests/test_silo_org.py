from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from integrations import silo_org
from integrations.imports import helpers
from users import silo_onboarding
from users.models import SiloManagerLogin, SiloOnboarding, SiloPersonalLibraries

SILO = "https://silo.example"


class FakeBloem:
    """Answers the organization API the way Silo does."""

    def __init__(self):
        self.calls = []
        self.matched = 1
        self.revision = 7
        self.stale_once = False
        self.libraries = [
            {"folder_id": 1, "name": "Film", "type": "movies", "access_kind": "owned"},
            {
                "folder_id": 2,
                "name": "Serier",
                "type": "shows",
                "access_kind": "entitled",
                "entitlement": {"status": "active"},
            },
            {
                "folder_id": 3,
                "name": "Slukket",
                "type": "movies",
                "access_kind": "entitled",
                "entitlement": {"status": "disabled"},
            },
        ]
        self.groups = [
            {
                "id": 10,
                "name": "Familie",
                "is_default": True,
                "library_ids": [1, 3],
                "max_streams": 2,
                "description": "",
            },
            {"id": 11, "name": "Venner", "is_default": False, "library_ids": None},
        ]
        self.people = [
            {
                "account_id": 5,
                "display_name": "Anna",
                "email": "a@x.dk",
                "status": "active",
                "security_revision": 3,
                "profiles": [{"id": 50, "name": "Anna", "group_id": 10}],
            },
        ]

    def __call__(self, method, path, token, body=None, *, idempotent=False):
        self.calls.append((method, path, token, body, idempotent))
        if path == "/organizations":
            return {
                "organizations": [
                    {"id": "org1", "name": "Silo", "membership_role": "admin"},
                ]
            }
        if path == "/admin/session":
            return {
                "access_token": "admin-token",
                "context": {"policy_revision": self.revision},
            }
        if self.stale_once and method != "GET":
            self.stale_once = False
            self.revision += 1
            raise silo_org.StaleError("stale")
        if path == "/admin/organization/libraries":
            return {"libraries": self.libraries}
        if path == "/admin/organization/groups" and method == "GET":
            return {"groups": [dict(g) for g in self.groups]}
        if path.startswith("/admin/organization/people?"):
            return {"items": [dict(p) for p in self.people], "next_cursor": None}
        if path.startswith("/admin/organization/people/policy-jobs/"):
            return {
                "job": {
                    "job_id": "job-1",
                    "status": "succeeded",
                    "succeeded": 1,
                    "skipped": [],
                    "failed": [],
                }
            }
        if path.startswith("/admin/organization/people/") and method == "GET":
            return {"person": self.people[0]}
        if path.startswith("/admin/organization/entitlement-cohorts"):
            return {
                "cohorts": [
                    {
                        "cohort_id": "c-old",
                        "name": "Gammel",
                        "archived": True,
                        "access_group_id": 10,
                    },
                    {
                        "cohort_id": "c-ven",
                        "name": "Venner",
                        "archived": False,
                        "access_group_id": 11,
                    },
                    {
                        "cohort_id": "c-fam",
                        "name": "Familie",
                        "archived": False,
                        "access_group_id": 10,
                    },
                ]
            }
        if path == "/admin/organization/people/selections":
            return {"selection": {"token": "sel-1", "matched": self.matched}}
        if path == "/admin/organization/people/policy-previews":
            return {
                "preview": {
                    "matched": self.matched,
                    "already_compliant": 0,
                    "ineligible_or_stale": 0,
                    "confirmation_token": "conf-1",
                }
            }
        if path == "/admin/organization/people/policy-jobs":
            return {"job": {"job_id": "job-1", "status": "running"}}
        if path == "/admin/organization/people/policy-jobs/job-1":
            return {
                "job": {
                    "job_id": "job-1",
                    "status": "succeeded",
                    "succeeded": 1,
                    "skipped": [],
                    "failed": [],
                }
            }
        if path == "/admin/organization/invitations":
            return {"invitation": {"id": 1}, "claim_token": "claim-123"}
        if path == "/admin/organization/groups" and method == "POST":
            group = {"id": 12 + len(self.groups) - 2, **(body or {})}
            group.pop("expected_revision", None)
            self.groups.append(group)
            return {"group": dict(group)}
        if path.startswith("/admin/organization/groups/"):
            group_id = int(path.rsplit("/", 1)[1])
            if method == "DELETE":
                self.groups = [g for g in self.groups if g["id"] != group_id]
                return {}
            for group in self.groups:
                if group["id"] == group_id:
                    group.update(
                        {
                            k: v
                            for k, v in (body or {}).items()
                            if k != "expected_revision"
                        }
                    )
                    return {"group": dict(group)}
        if "/profiles/" in path and method == "PATCH":
            profile_id = int(path.rsplit("/", 1)[1])
            for person in self.people:
                for profile in person["profiles"]:
                    if profile["id"] == profile_id:
                        profile["group_id"] = (body or {}).get("group_id")
            return {}
        return {"group": {"id": 12, **(body or {})}}


def save_login():
    return SiloManagerLogin.objects.create(
        username="boss",
        password=helpers.encrypt("hemmelig"),
    )


@override_settings(SILO_URL=SILO)
class OrgSessionTests(TestCase):
    def setUp(self):
        cache.clear()
        self.fake = FakeBloem()
        patches = [
            patch("integrations.silo_org._bloem", self.fake),
            patch("integrations.silo_onboard.sign_in", return_value=("user-token", {})),
            patch("integrations.silo_onboard.sign_out"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.login = save_login()

    def test_session_uses_saved_login_and_records_success(self):
        with silo_org.OrgSession() as org:
            self.assertIsNone(org.token)  # Signs in only when needed
            org.connect()
            self.assertEqual(org.token, "admin-token")
        self.login.refresh_from_db()
        self.assertEqual(self.login.organization_name, "Silo")
        self.assertIsNotNone(self.login.last_ok_at)
        session_call = next(c for c in self.fake.calls if c[1] == "/admin/session")
        self.assertEqual(
            session_call[3], {"scope": "organization", "organization_id": "org1"}
        )

    def test_no_login_saved(self):
        SiloManagerLogin.objects.all().delete()
        with self.assertRaises(silo_org.OrgError):
            silo_org.OrgSession()

    def test_disabled_libraries_are_never_returned(self):
        with silo_org.OrgSession() as org:
            names = [lib["name"] for lib in org.libraries()]
        self.assertEqual(names, ["Film", "Serier"])

    def test_update_group_sends_the_whole_group(self):
        with silo_org.OrgSession() as org:
            group = org.group("10")
            org.update_group(group, "Familien", "", ["1", "2"])
        method, path, _token, body, _idem = self.fake.calls[-1]
        self.assertEqual((method, path), ("PUT", "/admin/organization/groups/10"))
        self.assertEqual(body["max_streams"], 2)
        self.assertEqual(body["library_ids"], ["1", "2"])
        self.assertEqual(body["expected_revision"], 7)

    def test_stale_revision_reopens_session_and_retries(self):
        self.fake.stale_once = True
        with silo_org.OrgSession() as org:
            org.create_group("Ny", "", None)
        posts = [
            c
            for c in self.fake.calls
            if c[1] == "/admin/organization/groups" and c[0] == "POST"
        ]
        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[-1][3]["expected_revision"], 8)

    def test_profile_move_uses_the_persons_revision(self):
        with silo_org.OrgSession() as org:
            org.set_profile_group("5", "50", "11")
        method, path, _token, body, idempotent = self.fake.calls[-1]
        self.assertEqual(
            (method, path), ("PATCH", "/admin/organization/people/5/profiles/50")
        )
        self.assertEqual(body, {"expected_revision": 3, "group_id": 11})
        self.assertTrue(idempotent)

    @patch("integrations.silo_org.requests.post")
    def test_create_account_invites_and_accepts(self, post):
        post.return_value = MagicMock(
            ok=True,
            status_code=200,
            json=lambda: {"username": "ny.bruger", "tokens": {"access_token": "t"}},
        )
        with silo_org.OrgSession() as org:
            username = org.create_account("ny@x.dk", "Pass-word-1234", "11")
        self.assertEqual(username, "ny.bruger")
        invite = next(
            c for c in self.fake.calls if c[1] == "/admin/organization/invitations"
        )
        self.assertEqual(invite[3]["access_group_id"], 11)
        self.assertEqual(invite[3]["delivery"], "link")
        self.assertEqual(
            post.call_args.kwargs["json"],
            {"token": "claim-123", "email": "ny@x.dk", "password": "Pass-word-1234"},
        )

    @patch("integrations.silo_org.requests.post")
    def test_email_already_used(self, post):
        post.return_value = MagicMock(ok=False, status_code=409)
        with silo_org.OrgSession() as org, self.assertRaises(silo_org.OrgError):
            org.create_account("ny@x.dk", "Pass-word-1234", "11")

    def test_generated_password_is_long_enough(self):
        password = silo_org.generate_password()
        self.assertEqual(len(password), 14)
        self.assertNotIn("0", password)

    @patch("users.silo_onboarding.set_up")
    @patch("integrations.silo_org.OrgSession.create_account", return_value="ny.bruger")
    def test_create_users_sets_each_up(self, _create, set_up):
        admin = get_user_model().objects.create_user(
            username="admin", password="pw12345!"
        )
        new_user = get_user_model().objects.create_user(
            username="ny.bruger", password="x"
        )
        link = SiloOnboarding.objects.create(
            token="t",
            user=new_user,
            silo_username="ny.bruger",
            expires_at=timezone.now() + timedelta(days=7),
        )
        set_up.return_value = MagicMock(onboarding=link, notes=["ok"])
        with override_settings(RESEND_API_KEY=""):
            results = silo_onboarding.create_users(
                admin, ["ny@x.dk", "ikke-en-mail"], "11"
            )
        new_user.refresh_from_db()
        self.assertEqual(new_user.email, "ny@x.dk")
        self.assertEqual(results[0]["mail"].to, "ny@x.dk")
        self.assertEqual(results[0]["username"], "ny.bruger")
        self.assertEqual(set_up.call_args.args[1], "ny.bruger")
        self.assertEqual(set_up.call_args.args[2], results[0]["password"])
        self.assertIn("error", results[1])

    def test_parse_emails(self):
        self.assertEqual(
            silo_onboarding.parse_emails("A@x.dk, b@y.dk\nb@y.dk"),
            ["a@x.dk", "b@y.dk"],
        )


@override_settings(SILO_URL=SILO, ROOT_URLCONF="app.tests.admin_urls")
class GroupAdminPageTests(TestCase):
    def setUp(self):
        cache.clear()
        self.fake = FakeBloem()
        patches = [
            patch("integrations.silo_org._bloem", self.fake),
            patch("integrations.silo_onboard.sign_in", return_value=("user-token", {})),
            patch("integrations.silo_onboard.sign_out"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.admin = get_user_model().objects.create_user(
            username="admin",
            password="pw12345!",
            is_staff=True,
            is_superuser=True,
        )
        self.client.force_login(self.admin)

    def test_page_asks_for_login_first(self):
        response = self.client.get(reverse("admin:silotrack_silo_groups"))
        self.assertContains(response, "Der er ikke gemt noget Silo-administratorlogin")

    def test_page_hides_disabled_libraries(self):
        save_login()
        response = self.client.get(reverse("admin:silotrack_silo_groups"))
        self.assertContains(response, "Familie")
        self.assertContains(response, "Serier")
        self.assertContains(response, "Anna")
        self.assertNotContains(response, "Slukket")

    def test_saving_a_group_keeps_its_hidden_libraries(self):
        save_login()
        self.client.post(
            reverse("admin:silotrack_silo_groups"),
            {
                "action": "update",
                "group_id": "10",
                "name": "Familie",
                "library_ids": ["2", "3"],
            },
        )
        put = next(c for c in self.fake.calls if c[0] == "PUT")
        # 2 chosen; 3 is disabled so it cannot be chosen, but the group kept it
        self.assertEqual(put[3]["library_ids"], ["2", "3"])

    def test_all_libraries_sends_none(self):
        save_login()
        self.client.post(
            reverse("admin:silotrack_silo_groups"),
            {"action": "create", "name": "Alt", "all_libraries": "on"},
        )
        post = next(
            c for c in self.fake.calls if c[0] == "POST" and c[1].endswith("/groups")
        )
        self.assertIsNone(post[3]["library_ids"])

    def test_manager_login_is_tested_encrypted_and_never_shown(self):
        url = reverse("admin:silotrack_silo_connection")
        self.client.post(
            url,
            {
                "action": "manager_save",
                "manager_username": "boss",
                "manager_password": "hemmelig",
            },
        )
        login = SiloManagerLogin.current()
        self.assertEqual(login.credentials(), ("boss", "hemmelig"))
        self.assertNotIn("hemmelig", login.password)
        self.assertEqual(login.saved_by, self.admin)
        page = self.client.get(url)
        self.assertNotContains(page, "hemmelig")
        create = self.client.get(reverse("admin:silotrack_onboarding"))
        self.assertNotContains(create, "hemmelig")
        self.assertContains(create, "Familie")  # The group choice for new users

    def test_bad_manager_login_is_not_saved(self):
        with patch(
            "integrations.silo_onboard.sign_in",
            side_effect=silo_org.silo_onboard.SiloLoginError("nej"),
        ):
            self.client.post(
                reverse("admin:silotrack_silo_connection"),
                {
                    "action": "manager_save",
                    "manager_username": "boss",
                    "manager_password": "forkert",
                },
            )
        self.assertIsNone(SiloManagerLogin.current())


@override_settings(SILO_URL=SILO, ROOT_URLCONF="app.tests.admin_urls")
class PersonalLibrariesTests(TestCase):
    def setUp(self):
        cache.clear()
        self.fake = FakeBloem()
        patches = [
            patch("integrations.silo_org._bloem", self.fake),
            patch("integrations.silo_onboard.sign_in", return_value=("user-token", {})),
            patch("integrations.silo_onboard.sign_out"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        save_login()
        self.admin = get_user_model().objects.create_user(
            username="admin",
            password="pw12345!",
            is_staff=True,
            is_superuser=True,
        )
        self.client.force_login(self.admin)
        self.url = reverse("admin:silotrack_silo_person", args=["5"])

    def _call(self, path):
        return [c for c in self.fake.calls if c[1] == path]

    def _own_group(self):
        return next(
            (
                g
                for g in self.fake.groups
                if "[person:5]" in (g.get("description") or "")
            ),
            None,
        )

    def test_saving_gives_the_person_their_own_group(self):
        self.client.post(self.url, {"action": "save", "library_ids": ["2", "3"]})
        group = self._own_group()
        self.assertIsNotNone(group)
        self.assertEqual(group["name"], "Personlig: Anna")
        # 3 is disabled: it can never be chosen
        self.assertEqual(group["library_ids"], ["2"])
        self.assertEqual(self.fake.people[0]["profiles"][0]["group_id"], group["id"])
        record = SiloPersonalLibraries.objects.get(account_id="5")
        self.assertEqual(record.library_ids, ["2"])
        self.assertEqual(record.previous_groups, {"50": "10"})

    def test_saving_again_changes_the_same_group(self):
        self.client.post(self.url, {"action": "save", "library_ids": ["2"]})
        self.client.post(self.url, {"action": "save", "all_libraries": "on"})
        own = [
            g for g in self.fake.groups if "[person:5]" in (g.get("description") or "")
        ]
        self.assertEqual(len(own), 1)
        self.assertIsNone(own[0]["library_ids"])
        # Where they came from is still remembered
        self.assertEqual(
            SiloPersonalLibraries.objects.get(account_id="5").previous_groups,
            {"50": "10"},
        )

    def test_reset_moves_them_back_and_deletes_the_group(self):
        self.client.post(self.url, {"action": "save", "library_ids": ["1"]})
        self.client.post(self.url, {"action": "reset"})
        self.assertIsNone(self._own_group())
        self.assertEqual(str(self.fake.people[0]["profiles"][0]["group_id"]), "10")
        self.assertFalse(SiloPersonalLibraries.objects.exists())

    def test_page_shows_and_ticks_their_libraries_and_hides_disabled_ones(self):
        self.client.post(self.url, {"action": "save", "library_ids": ["1"]})
        response = self.client.get(self.url)
        self.assertContains(response, 'value="1" checked')
        self.assertContains(response, "Serier")
        self.assertNotContains(response, "Slukket")
        # The group they came from is shown, not their own
        self.assertContains(response, "Familie")

    def test_personal_groups_are_not_offered_as_groups(self):
        self.client.post(self.url, {"action": "save", "library_ids": ["1"]})
        cache.clear()
        page = self.client.get(reverse("admin:silotrack_silo_groups"))
        self.assertContains(page, "Egne biblioteker")
        self.assertNotContains(page, '<option value="12">')


class OrgCacheTests(OrgSessionTests):
    def test_lists_are_cached_until_something_changes(self):
        with silo_org.OrgSession() as org:
            org.groups()
        calls = len(self.fake.calls)
        with silo_org.OrgSession() as org:
            org.groups()
        self.assertEqual(len(self.fake.calls), calls)  # No sign-in, no fetch
        with silo_org.OrgSession() as org:
            org.create_group("Ny", "", None)
            before = len(self.fake.calls)
            org.groups()
        self.assertGreater(len(self.fake.calls), before)


@override_settings(SILO_URL=SILO)
class KeptSessionTests(TestCase):
    """The signed-in admin session is reused by later requests."""

    def setUp(self):
        cache.clear()
        self.fake = FakeBloem()
        self.sign_in = MagicMock(return_value=("user-token", {}))
        self.sign_out = MagicMock()
        patches = [
            patch("integrations.silo_org._bloem", self.fake),
            patch("integrations.silo_onboard.sign_in", self.sign_in),
            patch("integrations.silo_onboard.sign_out", self.sign_out),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.login = save_login()

    def test_second_request_reuses_the_session(self):
        """Signing in happens once; the session is not signed out."""
        with silo_org.OrgSession() as org:
            org.get("/organization/libraries", fresh=True)
        with silo_org.OrgSession() as org:
            org.get("/organization/libraries", fresh=True)
            self.assertTrue(org.reused)
        self.assertEqual(self.sign_in.call_count, 1)
        self.sign_out.assert_not_called()

    def test_the_kept_session_is_encrypted(self):
        """Neither token is stored in plain text."""
        with silo_org.OrgSession() as org:
            org.connect()
        stored = cache.get(silo_org._session_key(self.login))
        self.assertNotIn("admin-token", stored)
        self.assertNotIn("user-token", stored)

    def test_a_refused_kept_session_signs_in_again(self):
        """A 401 on the kept token drops it, signs in and retries once."""
        with silo_org.OrgSession() as org:
            org.connect()
        real = self.fake.__call__
        refused = {"done": False}

        def once_refused(method, path, token, body=None, *, idempotent=False):
            if path.startswith("/admin/organization") and not refused["done"]:
                refused["done"] = True
                raise silo_org.AuthError("expired")
            return real(method, path, token, body, idempotent=idempotent)

        with (
            patch("integrations.silo_org._bloem", side_effect=once_refused),
            silo_org.OrgSession() as org,
        ):
            answer = org.get("/organization/libraries", fresh=True)
        self.assertIn("libraries", answer)
        self.assertEqual(self.sign_in.call_count, 2)

    def test_a_changed_login_does_not_use_the_old_session(self):
        """Saving new credentials makes the next request sign in afresh."""
        with silo_org.OrgSession() as org:
            org.connect()
        self.login.password = helpers.encrypt("ny-kode")
        self.login.save()
        with silo_org.OrgSession() as org:
            org.connect()
            self.assertFalse(org.reused)
        self.assertEqual(self.sign_in.call_count, 2)

    def test_without_expiry_room_the_session_is_signed_out(self):
        """A token about to expire is not kept, and is signed out as before."""
        real = self.fake.__call__

        def short(method, path, token, body=None, *, idempotent=False):
            answer = real(method, path, token, body, idempotent=idempotent)
            if path == "/admin/session":
                answer = {**answer, "expires_in": 30}
            return answer

        with (
            patch("integrations.silo_org._bloem", side_effect=short),
            silo_org.OrgSession() as org,
        ):
            org.connect()
        self.sign_out.assert_called_once_with("user-token")
        self.assertIsNone(cache.get(silo_org._session_key(self.login)))
