"""Offline tests for the request cache's private-folder check on Windows
(request_cache._windows_not_private), run anywhere: the Windows branch is
switched on and the access list query (`_windows_security`) is faked, so
what is checked is the rule, on Linux CI too."""

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import request_cache

USER, OTHER = "S-1-5-21-1000-2000-3000-1001", "S-1-5-21-1000-2000-3000-1002"
SYSTEM, ADMINS, CREATOR_OWNER = "S-1-5-18", "S-1-5-32-544", "S-1-3-0"
EVERYONE, USERS, AUTHENTICATED = "S-1-1-0", "S-1-5-32-545", "S-1-5-11"
ALLOW, DENY = 0, 1
# A folder made under %LOCALAPPDATA%\Temp, as it inherits its access list.
PROFILE_TEMP = (USER, USER, [(ALLOW, SYSTEM), (ALLOW, ADMINS), (ALLOW, USER)])


class WindowsPrivateFolders(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "jems-request-cache-0"
        self.folder.mkdir()
        windows = patch.object(request_cache, "_WINDOWS", True)
        windows.start()
        self.addCleanup(windows.stop)
        self.security = PROFILE_TEMP
        self.asked = []
        query = patch.object(request_cache, "_windows_security", self.query)
        query.start()
        self.addCleanup(query.stop)

    def query(self, folder):
        self.asked.append(folder)
        if isinstance(self.security, Exception):
            raise self.security
        return self.security

    def private(self, security):
        self.security = security
        return request_cache._private(self.folder)

    def test_a_folder_of_this_users_own_in_their_profile_is_private(self):
        self.assertTrue(self.private(PROFILE_TEMP))
        self.assertEqual(self.asked, [self.folder])
        self.assertTrue(self.private((USER, USER, [(ALLOW, USER)])))
        # What is made inside goes to its maker (CREATOR OWNER), and a deny
        # entry only shuts someone out.
        self.assertTrue(self.private((USER, USER, [(ALLOW, USER), (ALLOW, CREATOR_OWNER), (DENY, EVERYONE)])))
        # An elevated administrator's folder may be owned by Administrators.
        self.assertTrue(self.private((USER, ADMINS, [(ALLOW, USER), (ALLOW, ADMINS)])))

    def test_a_folder_anyone_else_can_open_is_not(self):
        for other in (OTHER, EVERYONE, USERS, AUTHENTICATED):
            with self.subTest(other=other):
                self.assertFalse(self.private((USER, USER, [(ALLOW, USER), (ALLOW, other)])))

    def test_a_folder_owned_by_someone_else_is_not(self):
        self.assertFalse(self.private((USER, OTHER, [(ALLOW, USER)])))
        self.assertFalse(self.private((USER, SYSTEM, [(ALLOW, USER)])))
        self.assertFalse(self.private((USER, None, [(ALLOW, USER)])))

    def test_what_cannot_be_told_is_not_private(self):
        for security in (
            None,  # the query failed
            OSError("access denied"),  # it raised
            (None, USER, [(ALLOW, USER)]),  # this user unknown
            (USER, USER, None),  # no access list: open to everyone
            (USER, USER, [(ALLOW, None)]),  # an entry whose SID could not be read
            (USER, USER, [(ALLOW, USER), (5, None)]),  # an object entry, a kind not checked
            (USER, USER, [(9, USER)]),  # a callback entry
        ):
            with self.subTest(security=security):
                self.assertFalse(self.private(security))

    def test_a_link_or_junction_is_not_private(self):
        class Info:
            st_file_attributes = request_cache._REPARSE_POINT

        with patch.object(Path, "lstat", lambda path: Info()):
            self.assertEqual(request_cache._windows_not_private(self.folder), "a link or junction")
        self.assertEqual(self.asked, [])

    def test_the_reason_names_who_is_let_in(self):
        self.security = (USER, USER, [(ALLOW, USER), (ALLOW, EVERYONE)])
        self.assertIn(EVERYONE, request_cache._windows_not_private(self.folder))
        self.security = PROFILE_TEMP
        self.assertIsNone(request_cache._windows_not_private(self.folder))

    def test_every_folder_asked_about_is_checked(self):
        parent = self.folder.parent
        self.assertTrue(request_cache._private(self.folder, parent))
        self.assertEqual(self.asked, [self.folder, parent])
        self.asked.clear()
        self.security = (USER, USER, [(ALLOW, USERS)])
        self.assertFalse(request_cache._private(self.folder, parent))
        self.assertEqual(self.asked, [self.folder])

    def test_the_request_and_host_folders_follow_the_check(self):
        request = self.folder / "abc"
        request.mkdir()
        with patch.dict(os.environ, {request_cache.CACHE_ENV: str(request)}):
            self.assertEqual(request_cache.directory(), request)
            self.assertEqual(request_cache.host_folder(request, "iam-lookups"), self.folder / "iam-lookups")
            self.security = (USER, USER, [(ALLOW, USER), (ALLOW, USERS)])
            self.assertIsNone(request_cache.directory())
            self.assertIsNone(request_cache.host_folder(request, "iam-lookups"))

    def test_not_a_folder_is_never_asked_about(self):
        self.assertFalse(request_cache._private(self.folder / "missing"))
        self.assertEqual(self.asked, [])


class WithoutAnOwnerCheck(unittest.TestCase):
    def test_a_system_with_neither_check_fails_closed(self):
        with tempfile.TemporaryDirectory() as name, patch.object(request_cache, "_WINDOWS", False), \
                patch.object(request_cache, "os", SimpleNamespace()):
            self.assertFalse(request_cache._private(Path(name)))


@unittest.skipUnless(os.name == "nt", "the Windows API")
class OnWindows(unittest.TestCase):
    """On a Windows host, the real query: a folder made in the user's temp
    folder is private, and one opened to Users is not."""

    def test_a_new_temp_folder_is_private(self):
        with tempfile.TemporaryDirectory() as name:
            security = request_cache._windows_security(Path(name))
            self.assertIsNotNone(security)
            self.assertIsNone(request_cache._windows_not_private(Path(name)), security)

    def test_a_folder_opened_to_users_is_not(self):
        import subprocess

        with tempfile.TemporaryDirectory() as name:
            subprocess.run(["icacls", name, "/grant", "*S-1-5-32-545:(R)"], check=True, capture_output=True)
            self.assertIn("S-1-5-32-545", request_cache._windows_not_private(Path(name)) or "")


if __name__ == "__main__":
    unittest.main()
