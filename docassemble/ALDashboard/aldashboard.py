import os
import shutil
import subprocess
import re
import ast
import requests
import calendar
import json
import time
from importlib.metadata import distributions
from itertools import islice
from docassemble.webapp.daredis import r
from docassemble.webapp.users.models import UserModel, Role, UserRoles

try:
    from docassemble.webapp.interview.models import UserDict
except ModuleNotFoundError as err:
    if err.name not in {
        "docassemble.webapp.interview",
        "docassemble.webapp.interview.models",
    }:
        raise
    # docassemble < 1.10 defines interview models alongside user models.
    from docassemble.webapp.users.models import UserDict

from github import Github  # PyGithub
from flask import current_app, flash, redirect

# SQLAlchemy expressions are shared by both the legacy engine and Flask extension.
from sqlalchemy.sql import text
from sqlalchemy import bindparam, func, or_, select, tuple_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import joinedload
from redis import ConnectionPool, Redis
from redis.exceptions import RedisError
from typing import Any, List, Tuple, Dict, Optional, Callable, Set
import math
import docassemble.webapp.worker

try:
    from docassemble.webapp.utils.helpers import (
        user_can_edit_package,
        get_master_branch,
        install_git_package,
        should_run_create,
        install_pip_package,
        get_package_info,
    )
    from docassemble.webapp.main.helpers import restart_all
    from docassemble.webapp.utils.hooks import url_for
except ModuleNotFoundError as err:
    if err.name not in {
        "docassemble.webapp.utils",
        "docassemble.webapp.utils.helpers",
        "docassemble.webapp.utils.hooks",
        "docassemble.webapp.main",
        "docassemble.webapp.main.helpers",
    }:
        raise
    # docassemble < 1.10 exposes these objects from the legacy server module.
    from docassemble.webapp.server import (
        user_can_edit_package,
        get_master_branch,
        install_git_package,
        should_run_create,
        url_for,
        restart_all,
        install_pip_package,
        get_package_info,
    )
from docassemble.base.config import daconfig

try:
    from docassemble.webapp.cloud.utils import cloud
except ModuleNotFoundError as err:
    if err.name not in {
        "docassemble.webapp.cloud",
        "docassemble.webapp.cloud.utils",
    }:
        raise
    # docassemble < 1.10 exposes cloud storage from the backend module.
    from docassemble.webapp.backend import cloud
from docassemble.base.functions import get_session_variables, serializable_dict
from docassemble.base.util import (
    log,
    DAFile,
    DAObject,
    DAList,
    word,
    DAFileList,
    get_config,
    user_has_privilege,
    user_privileges,
    DACloudStorage,
    user_info,
    user_logged_in,
    get_user_info,
)

from ruamel.yaml import YAML
from ruamel.yaml.compat import StringIO
import werkzeug
from flask import send_file
from werkzeug.utils import secure_filename
import tempfile
import zipfile

import importlib.resources
from datetime import date, datetime, timedelta, timezone
from .database_compat import (
    database_session_scope as _db_session_scope,
    get_database_session as _get_db_session,
)
from .docassemble_compat import SavedFile

try:
    from docassemble.webapp.utils.filenames import (
        get_ext_and_mimetype,
        secure_filename_unicode_ok,
    )
    from docassemble.webapp.files.file_access import get_info_from_file_number
except ImportError as err:
    # A plain ImportError (rather than ModuleNotFoundError) means the module
    # exists but does not export the symbol, which is also a 1.9/1.10 layout
    # difference, so fall back in both cases.
    if err.name not in {
        "docassemble.webapp.utils",
        "docassemble.webapp.utils.filenames",
        "docassemble.webapp.files",
        "docassemble.webapp.files.file_access",
    }:
        raise
    from docassemble.webapp.backend import get_info_from_file_number
    from docassemble.webapp.files import get_ext_and_mimetype
    from docassemble.webapp.server import secure_filename_unicode_ok

__all__ = [
    "install_from_github_url",
    "reset",
    "speedy_get_users",
    "speedy_get_sessions",
    "SessionSearchCriteriaError",
    "build_session_search_criteria_text",
    "parse_session_search_criteria",
    "resolve_session_variable",
    "format_session_users",
    "get_users_and_name",
    "da_get_config",
    "da_get_config_as_file",
    "da_write_config",
    "ALPackageInstaller",
    "get_package_info",
    "github_url_to_package_name",
    "get_assemblyline_package_status",
    "install_from_pypi",
    "install_fonts",
    "list_installed_fonts",
    "dashboard_get_session_variables",
    "dashboard_find_session_filename",
    "dashboard_session_activity",
    "get_recent_interview_start_rows",
    "live_presence",
    "make_usage_rows",
    "compute_heatmap_styles",
    "nicer_interview_filename",
    "list_question_files_in_package",
    "list_question_files_in_docassemble_packages",
    "get_session_details",
    "increment_index_value",
    "get_current_index_value",
    "get_latest_s3_folder",
    "get_permitted_upload_details",
    "get_file_ids_associated_with_session",
    "get_files_associated_with_session",
    "build_session_files_zip",
    "download_file_by_id",
    "get_allowed_interview_filenames",
    "get_permitted_session_details",
    "get_session_file_for_download",
    "get_session_files_zip",
    "get_user_details",
    "can_access_user_sessions",
    "disable_user_mfa",
    "get_password_reset_link",
    "send_password_reset_email",
    "recent_account_activity_report",
    "inactive_developer_login_summary",
    "inactive_developer_account_report",
    "delete_inactive_developer_accounts",
    "is_user_privileged",
    "get_user_count",
    "get_users_and_name_by_ids",
    "search_users_by_email",
]


def install_from_github_url(url: str, branch: str = "", pat: Optional[str] = None):
    giturl = url.strip().rstrip("/")
    if pat:
        giturl = re.sub(r"^https://", f"https://{pat}:x-oauth-basic@", giturl)
    if isinstance(branch, str):
        branch = branch.strip()
    if not branch:
        branch = get_master_branch(giturl)
    packagename = re.sub(r"/*$", "", giturl)
    packagename = re.sub(r"^git+", "", packagename)
    packagename = re.sub(r"#.*", "", packagename)
    packagename = re.sub(r"\.git$", "", packagename)
    packagename = re.sub(r".*/", "", packagename)
    packagename = re.sub(r"^docassemble-", "docassemble.", packagename)
    if user_can_edit_package(giturl=giturl) and user_can_edit_package(
        pkgname=packagename
    ):
        install_git_package(packagename, giturl, branch)
    else:
        flash(word("You do not have permission to install this package."), "error")
    return packagename


def install_from_pypi(packagename: str):
    return install_pip_package(packagename, limitation=None)


def github_url_to_package_name(url: str) -> str:
    """Normalize a GitHub package URL to a python package name."""
    package_name = re.sub(r"/*$", "", str(url or "").strip())
    package_name = re.sub(r"^git+", "", package_name)
    package_name = re.sub(r"#.*", "", package_name)
    package_name = re.sub(r"\.git$", "", package_name)
    package_name = re.sub(r".*/", "", package_name)
    return re.sub(r"^docassemble-", "docassemble.", package_name)


def _get_github_version(giturl: str) -> Optional[str]:
    """
    Fetch the version from a GitHub repository's setup.py file.

    Args:
        giturl: Git repository URL (e.g., https://github.com/owner/repo)

    Returns:
        Version string if found, None otherwise.
    """
    if not giturl:
        return None

    try:
        # Extract owner and repo from URL
        # Handle various formats: https://github.com/owner/repo, https://github.com/owner/repo.git, etc.
        giturl = giturl.strip().rstrip("/")
        match = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?$", giturl)
        if not match:
            return None

        owner, repo = match.groups()

        # Fetch setup.py from default branch
        setup_url = f"https://raw.githubusercontent.com/{owner}/{repo}/HEAD/setup.py"
        response = requests.get(setup_url, timeout=5)
        if response.status_code != 200:
            return None

        # Extract version from setup.py
        # Look for patterns like: version="1.2.3" or version='1.2.3'
        version_match = re.search(r'version\s*=\s*["\']([^"\']+)["\']', response.text)
        if version_match:
            return version_match.group(1)
    except Exception:
        # Non-fatal: if we can't fetch version, just return None
        pass

    return None


def _parse_version_tuple(version_str: str) -> Tuple:
    """Convert version string to tuple of integers for comparison."""
    if not version_str:
        return ()
    try:
        return tuple(int(x) for x in version_str.split(".") if x.isdigit())
    except Exception:
        return ()


def _compare_versions(v1: str, v2: str) -> int:
    """
    Compare two version strings.

    Args:
        v1: First version
        v2: Second version

    Returns:
        -1 if v1 < v2, 0 if equal, 1 if v1 > v2
    """
    v1_tuple = _parse_version_tuple(v1)
    v2_tuple = _parse_version_tuple(v2)

    if not v1_tuple and not v2_tuple:
        return 0
    if not v1_tuple:
        return -1
    if not v2_tuple:
        return 1

    # Pad to same length with zeros
    max_len = max(len(v1_tuple), len(v2_tuple))
    v1_tuple = v1_tuple + (0,) * (max_len - len(v1_tuple))
    v2_tuple = v2_tuple + (0,) * (max_len - len(v2_tuple))

    if v1_tuple < v2_tuple:
        return -1
    elif v1_tuple > v2_tuple:
        return 1
    else:
        return 0


def _get_latest_version(
    installed: str, pypi: Optional[str], github: Optional[str]
) -> Tuple[str, str]:
    """
    Determine the latest available version among installed, pypi, and github versions.

    Args:
        installed: Installed version
        pypi: PyPI version (if available)
        github: GitHub version (if available)

    Returns:
        Tuple of (latest_version, source) where source is 'github', 'pypi', or 'installed'
    """
    candidates = []
    if installed:
        candidates.append((installed, "installed"))
    if pypi:
        candidates.append((pypi, "pypi"))
    if github:
        candidates.append((github, "github"))

    if not candidates:
        return (installed or "", "installed")

    # Find the maximum version
    latest = candidates[0]
    for version, source in candidates[1:]:
        if _compare_versions(version, latest[0]) > 0:
            latest = (version, source)

    return latest


def _installed_distribution_versions() -> Dict[str, str]:
    """Return installed distribution versions keyed by casefolded package name."""
    installed_versions: Dict[str, str] = {}
    for dist in distributions():
        dist_name = getattr(dist, "name", None)
        dist_version = getattr(dist, "version", None)
        if not dist_name:
            continue
        installed_versions[str(dist_name).casefold()] = str(dist_version or "")
    return installed_versions


def _package_info_by_name(
    pkg_versions: Optional[Dict[str, str]] = None,
    package_names: Optional[Set[str]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Return package metadata from docassemble package manager keyed by package name.

    NOTE: We get the actual installed version from importlib.metadata (pkg_versions)
    rather than from the docassemble Package object, since the Package object's
    version attribute may be unreliable or represent a different value.
    """
    if pkg_versions is None:
        pkg_versions = _installed_distribution_versions()
    package_keys = (
        {name.casefold() for name in package_names}
        if package_names is not None
        else None
    )
    if package_keys == set():
        return {}
    rows_by_name: Dict[str, Dict[str, Any]] = {}
    try:
        package_info = get_package_info()
        package_rows = (
            package_info[0] if isinstance(package_info, (list, tuple)) else []
        )
        for row in package_rows:
            package = getattr(row, "package", None)
            package_name = getattr(package, "name", None)
            if not package_name:
                continue

            pkg_type = str(getattr(package, "type", "") or "")
            pkg_giturl = str(getattr(package, "giturl", "") or "")

            # Get the actual installed version from package metadata
            package_key = str(package_name).casefold()
            if package_keys is not None and package_key not in package_keys:
                continue
            pkg_version = pkg_versions.get(package_key, "")

            # Get latest available version on GitHub if this is a git package
            github_version = None
            if pkg_giturl and pkg_type.lower() in ("git", ""):
                github_version = _get_github_version(pkg_giturl)

            # Determine the latest available version and where it comes from
            latest_version, latest_source = _get_latest_version(
                pkg_version, None, github_version
            )

            # Determine if package can be updated:
            # - Check docassemble's built-in flag, OR
            # - Any remote version (GitHub) is newer than installed
            can_update = bool(
                getattr(row, "can_update", False)
                or _compare_versions(latest_version, pkg_version) > 0
            )

            rows_by_name[str(package_name).casefold()] = {
                "name": str(package_name),
                "version": pkg_version,
                "can_update": can_update,
                "type": pkg_type,
                "giturl": pkg_giturl,
                "latest_version": latest_version,
                "latest_source": latest_source,
            }
    except Exception as ex:
        log(f"Error loading package info: {ex}")
        return {}
    return rows_by_name


def get_assemblyline_package_status(
    package_catalog: Dict[str, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Return package status for AssemblyLine package installer choices.

    Args:
        package_catalog: mapping of github URL -> metadata (label/help/package_name/etc).
    Returns:
        List of dicts with fields including url, package_name, label, installed,
        version, can_update, latest_version, latest_source, and optional.
    """
    installed_versions = _installed_distribution_versions()
    package_names = {
        str(
            (meta if isinstance(meta, dict) else {}).get("package_name")
            or github_url_to_package_name(url)
        ).casefold()
        for url, meta in package_catalog.items()
    }
    package_info = _package_info_by_name(
        pkg_versions=installed_versions, package_names=package_names
    )
    rows: List[Dict[str, Any]] = []

    for pkg_url, meta in package_catalog.items():
        metadata = meta if isinstance(meta, dict) else {}
        package_name = metadata.get("package_name") or github_url_to_package_name(
            pkg_url
        )
        package_key = str(package_name).casefold()
        package_row = package_info.get(package_key, {})
        installed = package_key in installed_versions or bool(package_row)
        version = installed_versions.get(package_key) or package_row.get("version", "")
        latest_version = package_row.get("latest_version", version)
        latest_source = package_row.get("latest_source", "installed")

        rows.append(
            {
                "url": pkg_url,
                "package_name": package_name,
                "label": metadata.get("label", package_name),
                "help": metadata.get("help", ""),
                "optional": bool(metadata.get("optional", False)),
                "installed": installed,
                "version": version,
                "latest_version": latest_version,
                "latest_source": latest_source,
                "can_update": bool(package_row.get("can_update", False)),
            }
        )
    return sorted(rows, key=lambda row: str(row.get("label", "")).casefold())


def reset(packagename=""):
    result = docassemble.webapp.worker.update_packages.apply_async(
        link=docassemble.webapp.worker.reset_server.s(
            run_create=should_run_create(packagename)
        )
    )
    return redirect(url_for("update_package_wait"))


def da_get_config_as_file():
    yaml = YAML()
    yaml.allow_duplicate_keys = True
    # try:
    with open(daconfig["config file"], "r", encoding="utf-8") as fp:
        content = fp.read()

    the_file = DAFile()
    the_file.initialize(filename="config.yml")
    the_file.write(content)
    return the_file


def da_get_config():
    yaml = YAML()
    yaml.allow_duplicate_keys = True
    # try:
    with open(daconfig["config file"], "r", encoding="utf-8") as fp:
        content = fp.read()
    data = yaml.load(content)
    return data
    # except:
    #  return None


def da_write_config(data: Dict):
    yaml = YAML()
    yaml.allow_duplicate_keys = True
    try:
        # ruamel.yaml has a big rant about why we shouldn't save the YAML output to a string,
        # but it's done upstream here so we will use the provided workaround
        # see https://yaml.readthedocs.io/en/latest/example.html?highlight=StringIO#output-of-dump-as-a-string
        stream = StringIO()
        yaml.dump(data, stream)
        yaml_data = stream.getvalue()
    except:
        log("Invalid configuration provided to da_write_config, skipping.")
        return None
    if cloud is not None:
        key = cloud.get_key("config.yml")
        key.set_contents_from_string(yaml_data)
    with open(daconfig["config file"], "w", encoding="utf-8") as fp:
        fp.write(yaml_data)
    restart_all()
    return True


def get_user_count() -> int:
    """
    Return the count of active (non-disabled) users on the server. Used to decide whether
    it's safe to load every user into a dropdown, or whether the list is too large to do that.
    """
    with _get_db_session() as session:
        statement = select(func.count(UserModel.id))
        count = session.scalar(statement)

    if count is None:
        return 0
    return count


def get_users_and_name_by_ids(ids: List[int]) -> List[Tuple[int, str, str, str]]:
    """
    Same shape as get_users_and_name(), but scoped to a specific list of user IDs instead of pulling
    every user in the database. Used to avoid loading the entire users table just to label a handful
    of already fetched session rows.
    """
    if not ids:
        return []

    statement = select(
        UserModel.id,
        UserModel.email,
        UserModel.first_name,
        UserModel.last_name,
        UserModel.nickname,
    ).where(UserModel.id.in_(ids))

    with _get_db_session() as session:
        users = session.execute(statement).all()

        results = []
        for user in users:
            user_id, email, first_name, last_name, nickname = user
            display_name = first_name or nickname or ""
            results.append((user_id, email or "", display_name, last_name or ""))
        return results


def search_users_by_email(
    wordstart: str,
    limit: int = 20,
    exclude_privileged: bool = False,
    search_names: bool = False,
) -> List[Tuple[int, str]]:
    """Find a bounded list of users for AJAX selectors.

    By default, match email prefixes. With ``search_names``, match text anywhere
    in the email or full display name, as in the small-server user picker.
    """
    wordstart = wordstart.strip()
    if not wordstart:
        return []

    match = UserModel.email.istartswith(wordstart, autoescape=True)
    if search_names:
        full_name = (
            func.coalesce(UserModel.first_name, "")
            + " "
            + func.coalesce(UserModel.last_name, "")
        )
        match = or_(
            UserModel.email.icontains(wordstart, autoescape=True),
            full_name.icontains(wordstart, autoescape=True),
            UserModel.nickname.icontains(wordstart, autoescape=True),
        )
    statement = select(
        UserModel.id,
        UserModel.email,
        UserModel.first_name,
        UserModel.last_name,
        UserModel.nickname,
    ).where(match)
    if exclude_privileged:
        statement = statement.where(
            ~UserModel.roles.any(Role.name.in_(["admin", "developer", "cron"]))
        )
    statement = statement.order_by(UserModel.email, UserModel.id).limit(limit)
    with _get_db_session() as session:
        users = session.execute(statement).all()

    results = []
    for user_id, email, first_name, last_name, nickname in users:
        label = " ".join(
            part for part in (email, first_name or nickname, last_name) if part
        )
        results.append((user_id, label or f"User ID {user_id}"))
    return results


def speedy_get_users() -> List[Dict[int, str]]:
    """
    Return a list of all users in the database. Possibly faster than get_user_list().
    """
    with _get_db_session() as session:
        the_users = session.execute(select(UserModel.id, UserModel.email)).all()

    return [{user[0]: user[1]} for user in the_users]


def get_users_and_name(
    limit_to_non_admin_or_developers: bool = False,
) -> List[Tuple[int, str, str, str]]:
    statement = select(
        UserModel.id,
        UserModel.email,
        UserModel.first_name,
        UserModel.last_name,
        UserModel.nickname,
    )

    if limit_to_non_admin_or_developers:
        statement = statement.where(
            ~UserModel.roles.any(Role.name.in_(["admin", "developer"]))
        )

    with _get_db_session() as session:
        users = session.execute(statement).all()
    return [(u[0], u[1] or "", u[2] or u[4] or "", u[3] or "") for u in users]


def get_user_details(user_id: int) -> Optional[Dict]:
    """Return a dictionary with details about a user, including privileges and MFA status.

    Args:
        user_id: The database ID of the user.

    Returns:
        A dictionary with user details, or None if the user is not found. Keys include:
        id, email, first_name, last_name, active, account_type, privileges (list of str),
        mfa_enabled (bool), mfa_type (str or None: "app", "sms", or None),
        last_login (datetime or None), session_count (int), and
        last_session_activity (datetime or None).
    """
    with _get_db_session() as session:
        user = (
            session.execute(
                select(UserModel)
                .options(joinedload(UserModel.roles))
                .where(UserModel.id == user_id)
            )
            .unique()
            .scalar_one_or_none()
        )
    if user is None:
        return None

    privileges = [role.name for role in user.roles]

    mfa_enabled = user.otp_secret is not None
    mfa_type: Optional[str] = None
    if mfa_enabled:
        if user.otp_secret and user.otp_secret.startswith(":phone:"):
            mfa_type = "sms"
        else:
            mfa_type = "app"

    account_type = re.sub(r"\$.*", "", user.social_id) if user.social_id else "unknown"

    session_summary = _user_session_summary(user.id)

    return {
        "id": user.id,
        "email": user.email,
        "first_name": user.first_name or user.nickname,
        "last_name": user.last_name,
        "active": user.active,
        "account_type": account_type,
        "privileges": privileges,
        "mfa_enabled": mfa_enabled,
        "mfa_type": mfa_type,
        "last_login": getattr(user, "last_login", None),
        "session_count": session_summary["session_count"],
        "last_session_activity": session_summary["last_session_activity"],
    }


def _current_user_permissions() -> Set[str]:
    """Return the current user's configured docassemble permissions."""
    if not user_logged_in():
        return set()
    try:
        return set(getattr(user_info(), "permissions", []) or [])
    except (AttributeError, TypeError, RuntimeError):
        return set()


def can_access_user_sessions(user_id: Optional[int] = None) -> bool:
    """Whether the current user may inspect another account's sessions.

    Docassemble's ``access_sessions`` permission grants access to other users'
    sessions. The user-centered entry point also requires ``access_user_info``.
    Non-admin support users may not use it to inspect protected accounts.
    """
    if not user_logged_in():
        return False
    if user_id is not None:
        try:
            target_user_id = int(user_id)
        except (TypeError, ValueError):
            return False
        if target_user_id == _resolve_current_user_id():
            return True
    if user_has_privilege(["admin", "developer"]):
        return True
    permissions = _current_user_permissions()
    if not {"access_sessions", "access_user_info"}.issubset(permissions):
        return False
    if user_id is None:
        return True
    privileged = is_user_privileged(target_user_id)
    return privileged is False


def disable_user_mfa(user_id: int) -> bool:
    """Disable two-factor authentication for a user by clearing their OTP secret.

    Args:
        user_id: The database ID of the user.

    Returns:
        True if MFA was disabled, False if the user was not found or MFA was already disabled.
    """
    with _db_session_scope() as session:
        user = session.execute(
            select(UserModel).where(UserModel.id == user_id)
        ).scalar_one_or_none()
        if user is None:
            return False
        if user.otp_secret is None:
            return False
        user.otp_secret = None
    return True


def is_user_privileged(user_id: int) -> Optional[bool]:
    """Check if a user has admin, developer, or cron privileges.

    Args:
        user_id: The database ID of the user.
    Returns:
        True if the user has any of the privileged roles, False if not, or None
        if the user could not be retrieved.
    """
    try:
        target_user_info = get_user_info(user_id)
    except Exception as ex:
        log(
            f"is_user_privileged: Error retrieving user info for user_id {user_id}: {ex}"
        )
        return None
    if target_user_info is None:
        return None
    return bool(
        {"admin", "developer", "cron"}.intersection(
            target_user_info.get("privileges", [])
        )
    )


def get_password_reset_link(user_id: int) -> Optional[str]:
    """Generate a password reset link for a specific user without sending an email.

    Args:
        user_id: The database ID of the user to generate the reset link for.

    Returns:
        A full password reset URL string, or None if the user is not found.
    """
    # Check top level authority
    if not user_logged_in() or (
        not user_has_privilege("admin")
        and not ("edit_user_password" in user_info().permissions)
    ):
        log(
            f"get_password_reset_link: Current user does not have permission to reset passwords."
        )
        return None

    # Enforce that the user is not an admin or developer, unless the current user is an admin or developer

    if is_user_privileged(user_id) and not user_has_privilege(["admin", "developer"]):
        log(
            f"get_password_reset_link: Cannot generate reset link for user {user_id} because target user is an admin or developer. Only admins can reset passwords for other admins or developers."
        )
        return None

    with _get_db_session() as session:
        user = session.execute(
            select(UserModel).where(UserModel.id == user_id)
        ).scalar_one_or_none()

    if user is None:
        log(f"get_password_reset_link: No user found with id {user_id}")
        return None

    user_manager = current_app.user_manager  # type: ignore[attr-defined]

    # Generate a secure token for password reset
    token = user_manager.generate_token(user.id)

    reset_link = url_for("user.reset_password", token=token, _external=True)

    return reset_link


def send_password_reset_email(user_id: int) -> Dict[str, Any]:
    """Ask docassemble's user manager to send its standard reset email.

    This deliberately uses the same authorization and protected-account rules
    as :func:`get_password_reset_link`, and delegates token generation, message
    templates, and delivery to docassemble's built-in forgot-password flow.
    """
    if not user_logged_in() or (
        not user_has_privilege("admin")
        and "edit_user_password" not in _current_user_permissions()
    ):
        log("send_password_reset_email: current user lacks permission")
        return {
            "sent": False,
            "message": "You do not have permission to send a reset email.",
        }

    if is_user_privileged(user_id) and not user_has_privilege(["admin", "developer"]):
        log(
            "send_password_reset_email: refusing protected target "
            f"user {user_id} for a non-admin support user"
        )
        return {
            "sent": False,
            "message": "Only an administrator can reset this account.",
        }

    with _get_db_session() as session:
        user = session.execute(
            select(UserModel).where(UserModel.id == user_id)
        ).scalar_one_or_none()

    if user is None or not user.email:
        log(f"send_password_reset_email: no email address for user {user_id}")
        return {
            "sent": False,
            "message": "This account does not have an email address.",
        }

    user_manager = current_app.user_manager  # type: ignore[attr-defined]
    if not getattr(user_manager, "enable_forgot_password", False):
        return {
            "sent": False,
            "message": "Password reset email is disabled on this server.",
        }
    if not current_app.config.get("ALLOW_CHANGING_PASSWORD", True):
        return {
            "sent": False,
            "message": "Password changes are disabled on this server.",
        }

    try:
        user_manager.send_reset_password_email(user.email)
    except Exception as error:
        log(
            "send_password_reset_email: delivery failed for "
            f"user {user_id}: {error.__class__.__name__}: {error}"
        )
        return {
            "sent": False,
            "message": "The server could not send the reset email.",
        }
    return {"sent": True, "message": "The password reset email was sent."}


def recent_account_activity_report(
    days: int = 30,
    user_limit: int = 200,
    anonymous_limit: int = 100,
) -> Dict[str, Any]:
    """Return recent login activity and grouped anonymous session activity.

    Anonymous activity is grouped by docassemble's temporary user identifier.
    The interview/session tables do not contain a reliable historical source IP.
    """
    if not can_access_user_sessions():
        return {"authorized": False, "users": [], "anonymous": []}
    try:
        days = min(365, max(1, int(days)))
    except (TypeError, ValueError):
        days = 30
    try:
        user_limit = min(500, max(1, int(user_limit)))
    except (TypeError, ValueError):
        user_limit = 200
    try:
        anonymous_limit = min(500, max(1, int(anonymous_limit)))
    except (TypeError, ValueError):
        anonymous_limit = 100
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)

    user_statement = (
        select(
            UserModel.id,
            UserModel.email,
            UserModel.first_name,
            UserModel.last_name,
            UserModel.last_login,
        )
        .where(
            UserModel.last_login.isnot(None),
            UserModel.last_login >= cutoff,
            ~UserModel.social_id.startswith("disabled$"),
        )
        .order_by(UserModel.last_login.desc())
        .limit(user_limit)
    )
    if not user_has_privilege(["admin", "developer"]):
        user_statement = user_statement.where(
            ~UserModel.roles.any(Role.name.in_(["admin", "developer", "cron"]))
        )

    recent_user_sessions_statement = text("""
        SELECT
            userdictkeys.user_id AS user_id,
            COUNT(DISTINCT userdictkeys.key) AS recent_session_count,
            MAX(userdict.modtime) AS last_session_activity
        FROM userdictkeys
        JOIN userdict
          ON userdict.key = userdictkeys.key
         AND userdict.filename = userdictkeys.filename
        WHERE userdictkeys.user_id IN :user_ids
          AND userdict.modtime >= :cutoff
        GROUP BY userdictkeys.user_id
    """).bindparams(bindparam("user_ids", expanding=True))

    anonymous_statement = text("""
        SELECT
            userdictkeys.temp_user_id AS temp_user_id,
            COUNT(DISTINCT userdictkeys.key) AS session_count,
            MAX(userdict.modtime) AS last_activity
        FROM userdictkeys
        JOIN userdict
          ON userdict.key = userdictkeys.key
         AND userdict.filename = userdictkeys.filename
        WHERE userdictkeys.user_id IS NULL
          AND userdictkeys.temp_user_id IS NOT NULL
          AND userdict.modtime >= :cutoff
        GROUP BY userdictkeys.temp_user_id
        ORDER BY last_activity DESC
        LIMIT :anonymous_limit
    """)

    with _get_db_session() as session:
        user_rows = session.execute(user_statement).all()
        if user_rows:
            recent_user_session_rows = session.execute(
                recent_user_sessions_statement,
                {"user_ids": [row.id for row in user_rows], "cutoff": cutoff},
            ).all()
        else:
            recent_user_session_rows = []
        anonymous_rows = session.execute(
            anonymous_statement,
            {"cutoff": cutoff, "anonymous_limit": anonymous_limit},
        ).all()

    recent_sessions_by_user = {
        row.user_id: {
            "recent_session_count": int(row.recent_session_count or 0),
            "last_session_activity": row.last_session_activity,
        }
        for row in recent_user_session_rows
    }

    return {
        "authorized": True,
        "days": days,
        "cutoff": cutoff,
        "users": [
            {
                "id": row.id,
                "email": row.email or "",
                "name": " ".join(
                    part for part in (row.first_name or "", row.last_name or "") if part
                ),
                "last_login": row.last_login,
                "recent_session_count": recent_sessions_by_user.get(row.id, {}).get(
                    "recent_session_count", 0
                ),
                "last_session_activity": recent_sessions_by_user.get(row.id, {}).get(
                    "last_session_activity"
                ),
            }
            for row in user_rows
        ],
        "anonymous": [
            {
                "temp_user_id": row.temp_user_id,
                "session_count": int(row.session_count or 0),
                "last_activity": row.last_activity,
            }
            for row in anonymous_rows
        ],
    }


PLAYGROUND_SECTIONS = (
    "playground",
    "playgroundtemplate",
    "playgroundstatic",
    "playgroundsources",
    "playgroundmodules",
    "playgroundpackages",
)


def _format_optional_datetime(value: Optional[datetime]) -> str:
    if value is None:
        return "Never"
    return value.strftime("%Y-%m-%d")


def _epoch_to_datetime(epoch_value: Optional[float]) -> Optional[datetime]:
    if epoch_value is None:
        return None
    return datetime.fromtimestamp(epoch_value, timezone.utc).replace(tzinfo=None)


def _latest_datetime(*values: Optional[datetime]) -> Optional[datetime]:
    real_values = [value for value in values if value is not None]
    if not real_values:
        return None
    return max(real_values)


def _months_ago(months: int) -> datetime:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    month_index = now.month - months - 1
    year = now.year + month_index // 12
    month = month_index % 12 + 1
    day = min(now.day, calendar.monthrange(year, month)[1])
    return now.replace(year=year, month=month, day=day)


def _resolve_current_user_id() -> Optional[int]:
    try:
        current_user_info = user_info()
        user_id = getattr(current_user_info, "id", None)
        if user_id is None and isinstance(current_user_info, dict):
            user_id = current_user_info.get("id")
        return int(user_id) if user_id is not None else None
    except (AttributeError, TypeError, ValueError, RuntimeError):
        return None


def _user_session_summary(user_id: int) -> Dict[str, Any]:
    with _get_db_session() as session:
        row = session.execute(
            select(
                func.count(func.distinct(UserDict.key)).label("session_count"),
                func.max(UserDict.modtime).label("last_session_activity"),
            ).where(UserDict.user_id == user_id)
        ).one_or_none()
    if row is None:
        return {"session_count": 0, "last_session_activity": None}
    return {
        "session_count": int(row.session_count or 0),
        "last_session_activity": row.last_session_activity,
    }


def inactive_developer_login_summary(months: int = 18) -> Dict[str, Any]:
    """Return a cheap login-only summary for the inactive developer report."""
    try:
        months = max(1, int(months))
    except Exception:
        months = 18

    cutoff_date = _months_ago(months)
    with _get_db_session() as session:
        developer_role = session.execute(
            select(Role).where(Role.name == "developer")
        ).scalar_one_or_none()
        total_users = session.scalar(
            select(func.count(UserModel.id)).where(
                ~UserModel.social_id.startswith("disabled$")
            )
        )
    if developer_role is None:
        return {
            "months": months,
            "cutoff_date": cutoff_date,
            "cutoff_date_display": _format_optional_datetime(cutoff_date),
            "total_users": int(total_users or 0),
            "developer_users": 0,
            "developer_users_not_logged_in_since_cutoff": 0,
            "developer_users_never_logged_in": 0,
        }

    developer_filters = (
        UserRoles.role_id == developer_role.id,
        UserModel.id.notin_([1, 2]),
        ~UserModel.social_id.startswith("disabled$"),
    )

    def developer_count(*extra_filters: Any) -> int:
        statement = (
            select(func.count(func.distinct(UserModel.id)))
            .select_from(UserModel)
            .join(UserRoles, UserRoles.user_id == UserModel.id)
            .where(*developer_filters, *extra_filters)
        )
        with _get_db_session() as session:
            return int(session.scalar(statement) or 0)

    return {
        "months": months,
        "cutoff_date": cutoff_date,
        "cutoff_date_display": _format_optional_datetime(cutoff_date),
        "total_users": int(total_users or 0),
        "developer_users": developer_count(),
        "developer_users_not_logged_in_since_cutoff": developer_count(
            or_(UserModel.last_login.is_(None), UserModel.last_login < cutoff_date)
        ),
        "developer_users_never_logged_in": developer_count(
            UserModel.last_login.is_(None)
        ),
    }


def _playground_summary(user_id: int) -> Dict[str, Any]:
    projects: Set[str] = set()
    total_files = 0
    module_files = 0
    package_files = 0
    latest_modtime: Optional[datetime] = None
    latest_file = ""

    for section in PLAYGROUND_SECTIONS:
        try:
            area = SavedFile(user_id, fix=False, section=section)
            files = [
                filename
                for filename in area.list_of_files()
                if os.path.basename(filename) != ".placeholder"
            ]
        except Exception as err:
            log(
                "inactive_developer_account_report: unable to list "
                f"{section} for user {user_id}: {err}"
            )
            continue

        for filename in files:
            total_files += 1
            if os.sep in filename:
                projects.add(filename.split(os.sep, 1)[0])
            else:
                projects.add("default")
            if section == "playgroundmodules" and filename.endswith(".py"):
                module_files += 1
            if section == "playgroundpackages":
                package_files += 1
            try:
                file_modtime = _epoch_to_datetime(area.get_modtime(filename=filename))
            except Exception:
                file_modtime = None
            if file_modtime is not None and (
                latest_modtime is None or file_modtime > latest_modtime
            ):
                latest_modtime = file_modtime
                latest_file = f"{section}/{filename}"

    return {
        "project_count": len(projects),
        "projects": sorted(projects),
        "file_count": total_files,
        "module_file_count": module_files,
        "package_file_count": package_files,
        "latest_playground_modtime": latest_modtime,
        "latest_playground_file": latest_file,
        "has_python_modules": module_files > 0,
    }


def _developer_user_rows() -> List[Any]:
    with _get_db_session() as session:
        return (
            session.execute(
                select(UserModel)
                .options(joinedload(UserModel.roles))
                .join(UserRoles, UserRoles.user_id == UserModel.id)
                .join(Role, Role.id == UserRoles.role_id)
                .where(
                    Role.name == "developer",
                    UserModel.id.notin_([1, 2]),
                    ~UserModel.social_id.startswith("disabled$"),
                )
                .distinct()
            )
            .unique()
            .scalars()
            .all()
        )


def inactive_developer_account_report(
    months: int = 18, requesting_user_id: Optional[int] = None
) -> List[Dict[str, Any]]:
    """Return developer accounts with no recent login, session, or playground activity."""
    try:
        months = max(1, int(months))
    except Exception:
        months = 18

    cutoff_date = _months_ago(months)
    if requesting_user_id is None:
        requesting_user_id = _resolve_current_user_id()
    rows: List[Dict[str, Any]] = []

    for user in _developer_user_rows():
        if requesting_user_id is not None and user.id == requesting_user_id:
            continue
        privileges = sorted(role.name for role in user.roles)

        session_summary = _user_session_summary(user.id)
        playground_summary = _playground_summary(user.id)
        last_activity = _latest_datetime(
            user.last_login,
            session_summary["last_session_activity"],
            playground_summary["latest_playground_modtime"],
        )
        if last_activity is not None and last_activity >= cutoff_date:
            continue

        row = {
            "id": user.id,
            "email": user.email or "",
            "name": " ".join(
                part for part in [user.first_name or "", user.last_name or ""] if part
            ).strip(),
            "active": bool(user.active),
            "privileges": privileges,
            "last_login": user.last_login,
            "last_login_display": _format_optional_datetime(user.last_login),
            "last_session_activity": session_summary["last_session_activity"],
            "last_session_activity_display": _format_optional_datetime(
                session_summary["last_session_activity"]
            ),
            "session_count": session_summary["session_count"],
            "last_activity": last_activity,
            "last_activity_display": _format_optional_datetime(last_activity),
            "cutoff_date": cutoff_date,
            "cutoff_date_display": _format_optional_datetime(cutoff_date),
        }
        row.update(playground_summary)
        row["latest_playground_modtime_display"] = _format_optional_datetime(
            row["latest_playground_modtime"]
        )
        rows.append(row)

    rows.sort(key=lambda item: item["last_activity"] or datetime(1900, 1, 1))
    return rows


def delete_inactive_developer_accounts(
    user_ids: List[int],
    months: int = 18,
    delete_shared: bool = False,
    restart_if_needed: bool = True,
    requesting_user_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Delete selected stale developer accounts through docassemble's built-in cleanup."""
    from docassemble.webapp.daredis import r, r_user

    user_interviews: Callable[..., Any]
    try:
        from docassemble.base.hooks import user_interviews as modern_user_interviews
        from docassemble.webapp.interview.helpers import delete_user_data

        user_interviews = modern_user_interviews
    except ModuleNotFoundError as err:
        if err.name not in {
            "docassemble.base.hooks",
            "docassemble.webapp.interview",
            "docassemble.webapp.interview.helpers",
        }:
            raise
        # docassemble < 1.10 keeps these implementations in legacy modules.
        from docassemble.webapp.server import user_interviews as legacy_user_interviews
        from docassemble.webapp.backend import (
            delete_user_data as legacy_delete_user_data,
        )

        user_interviews = legacy_user_interviews
        delete_user_data = legacy_delete_user_data

    if requesting_user_id is None:
        requesting_user_id = _resolve_current_user_id()
    candidate_lookup = {
        int(row["id"]): row
        for row in inactive_developer_account_report(
            months, requesting_user_id=requesting_user_id
        )
    }
    deleted: List[Dict[str, Any]] = []
    skipped: List[int] = []
    restart_needed = False

    for raw_user_id in user_ids or []:
        try:
            user_id = int(raw_user_id)
        except Exception:
            continue
        row = candidate_lookup.get(user_id)
        if row is None or user_id in (1, 2) or user_id == requesting_user_id:
            skipped.append(user_id)
            continue
        restart_needed = restart_needed or bool(row.get("has_python_modules"))
        user_interviews(
            user_id=user_id,
            secret=None,
            exclude_invalid=False,
            action="delete_all",
            delete_shared=delete_shared,
            admin=True,
        )
        delete_user_data(user_id, r, r_user)
        deleted.append(row)

    if restart_needed and restart_if_needed:
        restart_all()

    return {
        "deleted": deleted,
        "deleted_count": len(deleted),
        "skipped": skipped,
        "restart_needed": restart_needed,
        "restart_requested": bool(restart_needed and restart_if_needed),
    }


class SessionSearchCriteriaError(ValueError):
    """Raised when a session-search criterion is malformed or unsafe."""


class _SessionSearchPathPart:
    def __init__(self, kind: str, value: Any):
        self.kind = kind
        self.value = value


def _split_session_search_criterion(line: str) -> Tuple[str, str]:
    """Split ``path = value`` at an equals sign outside quotes and brackets."""
    quote: Optional[str] = None
    escaped = False
    depth = 0
    for index, character in enumerate(line):
        if escaped:
            escaped = False
            continue
        if quote:
            if character == "\\":
                escaped = True
            elif character == quote:
                quote = None
            continue
        if character in {"'", '"'}:
            quote = character
        elif character in "([":
            depth += 1
        elif character in ")]":
            depth -= 1
        elif character == "=" and depth == 0:
            return line[:index].strip(), line[index + 1 :].strip()
    raise SessionSearchCriteriaError(
        "Each filter must use the format variable_name = partial text."
    )


def _parse_session_search_path(path: str) -> List[_SessionSearchPathPart]:
    try:
        node = ast.parse(path, mode="eval").body
    except (SyntaxError, ValueError) as error:
        raise SessionSearchCriteriaError(f"Invalid variable path: {path}") from error

    parts: List[_SessionSearchPathPart] = []

    def visit(current: ast.AST) -> None:
        if isinstance(current, ast.Name):
            if current.id.startswith("_"):
                raise SessionSearchCriteriaError(f"Unsafe variable path: {path}")
            parts.append(_SessionSearchPathPart("name", current.id))
            return
        if isinstance(current, ast.Attribute):
            visit(current.value)
            if current.attr.startswith("_"):
                raise SessionSearchCriteriaError(f"Unsafe variable path: {path}")
            parts.append(_SessionSearchPathPart("attribute", current.attr))
            return
        if isinstance(current, ast.Subscript):
            visit(current.value)
            slice_node = current.slice
            if isinstance(slice_node, ast.Constant) and isinstance(
                slice_node.value, (str, int)
            ):
                parts.append(_SessionSearchPathPart("item", slice_node.value))
                return
            raise SessionSearchCriteriaError(
                f"Only quoted keys and integer indexes are allowed in: {path}"
            )
        raise SessionSearchCriteriaError(
            f"Only names, attributes, quoted keys, and integer indexes are allowed in: {path}"
        )

    visit(node)
    return parts


def parse_session_search_criteria(criteria_text: str) -> List[Dict[str, str]]:
    """Parse one case-insensitive partial-match criterion per nonblank line."""
    criteria: List[Dict[str, str]] = []
    for line_number, raw_line in enumerate(str(criteria_text or "").splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            path, query = _split_session_search_criterion(line)
            if not path or not query:
                raise SessionSearchCriteriaError(
                    "Both the variable path and partial text are required."
                )
            _parse_session_search_path(path)
        except SessionSearchCriteriaError as error:
            raise SessionSearchCriteriaError(f"Line {line_number}: {error}") from error
        criteria.append({"path": path, "query": query})
    if not criteria:
        raise SessionSearchCriteriaError("Enter at least one filter.")
    return criteria


def build_session_search_criteria_text(
    variable_name: str,
    variable_value: str,
    *,
    use_advanced_filters: bool = False,
    advanced_criteria_text: str = "",
) -> str:
    """Return the criteria text submitted to the session-search parser."""
    if use_advanced_filters:
        return str(advanced_criteria_text or "").strip()
    return f"{str(variable_name or '').strip()} = {str(variable_value or '').strip()}"


def resolve_session_variable(variables: Dict[str, Any], path: str) -> Any:
    """Resolve a restricted Python-style path without using ``eval``."""
    value: Any = variables
    for part in _parse_session_search_path(path):
        if part.kind in {"name", "item"}:
            value = value[part.value]
        else:
            value = (
                value[part.value]
                if isinstance(value, dict) and part.value in value
                else getattr(value, part.value)
            )
    return value


def _display_session_value(value: Any) -> str:
    try:
        return str(value)
    except Exception:
        return f"<{type(value).__name__}>"


def _session_matches_criteria(
    filename: str, session_id: str, criteria: List[Dict[str, str]]
) -> bool:
    variables = get_session_variables(filename, session_id, secret=None, simplify=False)
    for criterion in criteria:
        value = resolve_session_variable(variables, criterion["path"])
        if (
            criterion["query"].casefold()
            not in _display_session_value(value).casefold()
        ):
            return False
    return True


def _iso_date_text(value: Any) -> str:
    if not value:
        return ""
    if hasattr(value, "format_date"):
        return value.format_date("yyyy-MM-dd")
    if isinstance(value, date):
        return value.isoformat()
    return str(value).strip()


def format_session_users(session: Any, users_by_id: Dict[int, str]) -> str:
    """Return a readable list of users associated with a session row or dict."""
    if isinstance(session, dict):
        raw_user_ids = session.get("user_ids")
        if raw_user_ids is None:
            raw_user_ids = session.get("user_id")
    else:
        raw_user_ids = getattr(session, "user_ids", None)
        if raw_user_ids is None:
            raw_user_ids = getattr(session, "user_id", None)
    if not raw_user_ids:
        return "Anonymous"

    candidate_user_ids: List[Any]
    if isinstance(raw_user_ids, str):
        candidate_user_ids = raw_user_ids.split(",")
    elif isinstance(raw_user_ids, (list, tuple, set)):
        candidate_user_ids = list(raw_user_ids)
    else:
        candidate_user_ids = [raw_user_ids]

    user_labels: List[str] = []
    seen_user_ids: Set[int] = set()
    for raw_user_id in candidate_user_ids:
        try:
            user_id = int(raw_user_id)
        except (TypeError, ValueError):
            continue
        if user_id in seen_user_ids:
            continue
        seen_user_ids.add(user_id)
        if user_id in users_by_id:
            user_labels.append(users_by_id[user_id])
        else:
            try:
                user_record = get_users_and_name_by_ids([user_id])
                if user_record:
                    _, email, first_name, last_name = user_record[0]
                    label = f"{email} {first_name} {last_name}".strip()
                    users_by_id[user_id] = label or f"User ID {user_id}"
                    user_labels.append(users_by_id[user_id])
                else:
                    # Cache the placeholder too, so a deleted user id that shows
                    # up on many rows only costs one query.
                    users_by_id[user_id] = f"User ID {user_id}"
                    user_labels.append(users_by_id[user_id])
            except Exception:
                user_labels.append(f"User ID {user_id}")

    return ", ".join(user_labels) if user_labels else "Anonymous"


def speedy_get_sessions(
    user_id: Optional[int] = None,
    temp_user_id: Optional[int] = None,
    filename: Optional[str] = None,
    filter_step1: bool = True,
    metadata_key_name: str = "metadata",
    start_date: Optional[Any] = None,
    end_date: Optional[Any] = None,
    search_criteria_text: Optional[str] = None,
) -> List[Tuple]:
    """
    Return the 500 most recently active sessions, optionally tied to a registered
    user ID or an anonymous temporary-user ID.

    Each session is a tuple with named columns:
    filename,
    user_id,
    modtime,
    key
    """
    get_sessions_query = text("""
WITH mostrecent AS (
    SELECT
        key,
        MAX(modtime) AS modtime,
        COUNT(key) AS num_keys
    FROM userdict
    WHERE
        (user_id = :user_id OR :user_id IS NULL)
        AND (
            :temp_user_id IS NULL
            OR EXISTS (
                SELECT 1
                FROM userdictkeys AS target_user
                WHERE target_user.key = userdict.key
                  AND target_user.filename = userdict.filename
                  AND target_user.temp_user_id = :temp_user_id
            )
        )
        AND (filename = :filename OR :filename IS NULL)
    GROUP BY key
    HAVING
        (COUNT(key) > 1 OR :filter_step1 = FALSE)
        AND (:start_date IS NULL OR DATE(MAX(modtime)) >= CAST(:start_date AS DATE))
        AND (:end_date IS NULL OR DATE(MAX(modtime)) <= CAST(:end_date AS DATE))
    ORDER BY modtime DESC
    LIMIT 500
),
joined_users AS (
    SELECT
        userdictkeys.key,
        MIN(userdictkeys.user_id) AS user_id,
        STRING_AGG(DISTINCT CAST(userdictkeys.user_id AS TEXT), ',') AS user_ids
    FROM userdictkeys
    JOIN mostrecent ON mostrecent.key = userdictkeys.key
    GROUP BY userdictkeys.key
)
SELECT 
    userdict.filename as filename,
    mostrecent.num_keys,
    joined_users.user_id as user_id,
    joined_users.user_ids as user_ids,
    mostrecent.modtime as modtime,  -- This retrieves the most recent modification time for each key
    userdict.key as key,
    jsonstorage.data->>'auto_title' as auto_title,
    jsonstorage.data->>'title' as title,
    jsonstorage.data->>'description' as description,
    jsonstorage.data->>'steps' as steps,
    jsonstorage.data->>'progress' as progress
FROM mostrecent
JOIN userdict
    ON userdict.key = mostrecent.key AND userdict.modtime = mostrecent.modtime
LEFT JOIN joined_users ON joined_users.key = userdict.key
LEFT JOIN 
    jsonstorage ON jsonstorage.key = userdict.key AND jsonstorage.tags = :metadata
WHERE
    (userdict.user_id = :user_id OR :user_id IS NULL)
    AND (
        :temp_user_id IS NULL
        OR EXISTS (
            SELECT 1
            FROM userdictkeys AS target_user
            WHERE target_user.key = userdict.key
              AND target_user.filename = userdict.filename
              AND target_user.temp_user_id = :temp_user_id
        )
    )
    AND (userdict.filename = :filename OR :filename IS NULL)
ORDER BY 
    modtime DESC 
LIMIT 500;
        """)
    if user_id is not None and temp_user_id is not None:
        raise ValueError("Filter by either user_id or temp_user_id, not both.")
    if user_id and not can_access_user_sessions(user_id):
        raise Exception("You do not have permission to view this user's sessions.")
    if temp_user_id is not None:
        if not can_access_user_sessions():
            raise Exception(
                "You do not have permission to view this anonymous user's sessions."
            )
        try:
            temp_user_id = int(temp_user_id)
        except (TypeError, ValueError) as error:
            raise ValueError("Invalid temporary user ID.") from error
    if not filename:
        if not can_access_user_sessions():
            raise Exception(
                "You must provide a filename to filter sessions unless you have access to other users' sessions."
            )
        filename = None  # Explicitly treat empty string as equivalent to None
    if not user_id:
        user_id = None

    # Ensure filter_step1 is a boolean
    filter_step1 = bool(filter_step1)
    start_date_text = _iso_date_text(start_date) or None
    end_date_text = _iso_date_text(end_date) or None
    criteria = (
        parse_session_search_criteria(search_criteria_text)
        if search_criteria_text
        else []
    )

    with _get_db_session() as session:
        rows = list(
            session.execute(
                get_sessions_query,
                {
                    "user_id": user_id,
                    "temp_user_id": temp_user_id,
                    "filename": filename,
                    "filter_step1": filter_step1,
                    "metadata": metadata_key_name,
                    "start_date": start_date_text,
                    "end_date": end_date_text,
                },
            )
        )
    sessions = []
    for row in rows:
        session_id = str(row.key or "")
        if not session_id:
            continue
        if criteria:
            try:
                if not _session_matches_criteria(row.filename, session_id, criteria):
                    continue
            except (AttributeError, IndexError, KeyError, TypeError, ValueError):
                continue
            except Exception as error:
                log(
                    "speedy_get_sessions: skipped session "
                    f"{session_id} for {row.filename} because it could not be loaded: {error}"
                )
                continue
        sessions.append(row)

    return sessions


def get_session_details(
    session_id: str, yaml_filename: Optional[str] = None
) -> Dict[str, Any]:
    """
    Get details for a session ID, optionally scoped to one interview filename.
    """
    session_id = str(session_id or "").strip()
    if not session_id:
        raise ValueError("Session ID must not be empty.")

    query = text("""
        SELECT
            userdict.filename as filename,
            userdict.user_id as user_id,
            joined_users.user_ids as user_ids,
            userdict.modtime as modtime,
            userdict.key as key,
            jsonstorage.data->>'auto_title' as auto_title,
            jsonstorage.data->>'title' as title,
            jsonstorage.data->>'description' as description,
            jsonstorage.data->>'steps' as steps,
            jsonstorage.data->>'progress' as progress
        FROM userdict
        LEFT JOIN (
            SELECT
                key,
                STRING_AGG(DISTINCT CAST(user_id AS TEXT), ',') AS user_ids
            FROM userdictkeys
            GROUP BY key
        ) joined_users ON joined_users.key = userdict.key
        LEFT JOIN jsonstorage ON jsonstorage.key = userdict.key AND jsonstorage.tags = 'metadata'
        WHERE userdict.key = :session_id
          AND (:yaml_filename IS NULL OR userdict.filename = :yaml_filename)
        ORDER BY userdict.modtime DESC
        LIMIT 1;
        """)
    with _get_db_session() as session:
        rs = session.execute(
            query,
            {
                "session_id": session_id,
                "yaml_filename": yaml_filename or None,
            },
        )
        session_details = rs.fetchone()

    if session_details is None:
        raise ValueError(f"No session found with ID: {session_id}")

    return {
        "filename": session_details.filename,
        "user_id": session_details.user_id,
        "user_ids": session_details.user_ids,
        "modtime": session_details.modtime,
        "key": session_details.key,
        "auto_title": session_details.auto_title,
        "title": session_details.title,
        "description": session_details.description,
        "steps": session_details.steps,
        "progress": session_details.progress,
    }


def get_upload_details(file_id: Any) -> Optional[Dict[str, Any]]:
    """Resolve a docassemble file number to its upload and owning session."""
    requested_file_id = str(file_id or "").strip()
    # `isdigit()` alone is True for non-decimal digits like "\u00b2", which `int()`
    # rejects, so check for ASCII digits before converting.
    if not (requested_file_id.isascii() and requested_file_id.isdigit()):
        return None

    query = text("""
        SELECT indexno, key, yamlfile, filename
        FROM uploads
        WHERE indexno = :file_id
        LIMIT 1
    """)
    with _get_db_session() as session:
        upload = session.execute(query, {"file_id": int(requested_file_id)}).fetchone()

    if upload is None:
        return None
    return {
        "file_id": int(upload.indexno),
        "key": upload.key,
        "yamlfile": upload.yamlfile,
        "filename": upload.filename,
    }


def get_permitted_upload_details(file_id: Any) -> Optional[Dict[str, Any]]:
    """
    Resolve a file number and return it only when the current user may see it.

    Both the upload's interview and its owning session are resolved from the
    database rather than trusted from the caller, so an action argument can't be
    used to get around the interview-viewer allow-list.
    """
    upload = get_upload_details(file_id)
    if not upload or not upload.get("key"):
        return None
    # The upload's own interview has to be checked separately from the session's:
    # one session key can have userdict rows for more than one interview, and
    # `get_session_details()` only reports the most recently modified one.
    allowed_filenames = get_allowed_interview_filenames()
    if (
        allowed_filenames is not None
        and upload.get("yamlfile") not in allowed_filenames
    ):
        log(
            f"get_permitted_upload_details: user {user_info().id if user_logged_in() else 'anonymous'} "
            f"is not allowed to view interview {upload.get('yamlfile')} for file {upload.get('file_id')}"
        )
        return None
    session_details = get_permitted_session_details(
        upload["key"], yaml_filename=upload.get("yamlfile")
    )
    if not session_details:
        return None
    return {**upload, "session": session_details}


def get_file_ids_associated_with_session(
    session_id: str, yaml_filename: Optional[str] = None
) -> List[int]:
    """
    Get a list of file IDs associated with a given session ID.
    """
    session_id = str(session_id or "").strip()
    if not session_id:
        return []
    query = text("""
        SELECT indexno
        FROM uploads
        WHERE key = :session_id
          AND (:yaml_filename IS NULL OR yamlfile = :yaml_filename)
        ORDER BY indexno
    """)
    with _get_db_session() as session:
        rs = session.execute(
            query, {"session_id": session_id, "yaml_filename": yaml_filename or None}
        )
        file_ids = [row.indexno for row in rs]
    return file_ids


def get_files_associated_with_session(
    session_id: str,
    yaml_filename: Optional[str] = None,
    privileged: Optional[bool] = False,
    uids: Optional[List[Any]] = None,
) -> List[Dict[str, Any]]:
    """
    Return metadata for files associated with a session.
    """
    session_id = str(session_id or "").strip()
    if not session_id:
        return []
    files: List[Dict[str, Any]] = []
    query = text("""
        SELECT indexno, filename
        FROM uploads
        WHERE key = :session_id
          AND (:yaml_filename IS NULL OR yamlfile = :yaml_filename)
        ORDER BY indexno
    """)
    with _get_db_session() as session:
        rs = session.execute(
            query, {"session_id": session_id, "yaml_filename": yaml_filename or None}
        )
        upload_rows = list(rs)

    for row in upload_rows:
        file_id = int(row.indexno)
        raw_filename = row.filename or f"file-{file_id}"
        extension, mimetype = get_ext_and_mimetype(raw_filename)
        if not extension:
            log(
                f"get_files_associated_with_session: skipping file {file_id} in session "
                f"{session_id} because {raw_filename!r} has no extension"
            )
            continue
        fullpath = None
        filename = raw_filename
        try:
            file_info = get_info_from_file_number(
                file_id, privileged=privileged, uids=uids
            )
            candidate_path = file_info.get("fullpath") or file_info.get("path")
            if candidate_path and extension and not os.path.isfile(candidate_path):
                if os.path.isfile(f"{candidate_path}.{extension}"):
                    candidate_path = f"{candidate_path}.{extension}"
            if candidate_path and os.path.isfile(candidate_path):
                fullpath = candidate_path
                filename = file_info.get("filename") or raw_filename
                mimetype = file_info.get("mimetype") or mimetype
        except Exception as err:
            log(
                f"get_files_associated_with_session: get_info_from_file_number failed for "
                f"file {file_id} in session {session_id}: {err}"
            )

        if not fullpath:
            try:
                sf = SavedFile(file_id, extension=extension, fix=True)
                sf_path = f"{sf.path}.{extension}"
                if os.path.isfile(sf_path):
                    fullpath = sf_path
                    filename = raw_filename
            except Exception as err:
                log(
                    f"get_files_associated_with_session: skipping file {file_id} in session "
                    f"{session_id} because it could not be located on disk: {err}"
                )
                continue

        if not fullpath or not os.path.isfile(fullpath):
            log(
                f"get_files_associated_with_session: skipping file {file_id} in session "
                f"{session_id} because it is missing from disk"
            )
            continue

        files.append(
            {
                "file_id": file_id,
                "filename": filename,
                "path": fullpath,
                "fullpath": fullpath,
                "mimetype": mimetype,
                "extension": extension,
            }
        )
    return files


def build_session_files_zip(
    session_id: str,
    yaml_filename: Optional[str] = None,
    privileged: Optional[bool] = False,
    uids: Optional[List[Any]] = None,
) -> Optional[str]:
    """
    Build a temporary ZIP containing all files associated with a session.
    Returns the ZIP path or None if no files were found.
    """
    files = get_files_associated_with_session(
        session_id=session_id,
        yaml_filename=yaml_filename,
        privileged=privileged,
        uids=uids,
    )
    if not files:
        return None

    safe_session_id = secure_filename_unicode_ok(str(session_id))
    tmp = tempfile.NamedTemporaryFile(
        delete=False, suffix=f"-session-{safe_session_id}.zip"
    )
    zip_path = tmp.name
    tmp.close()

    used_names = set()
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for item in files:
            file_id = item["file_id"]
            src_path = item.get("fullpath") or item.get("path")
            if not src_path or not os.path.isfile(src_path):
                continue
            candidate = secure_filename_unicode_ok(
                item.get("filename") or f"file-{file_id}"
            )
            if not candidate:
                candidate = f"file-{file_id}"
            arcname = candidate
            if arcname in used_names:
                arcname = f"{file_id}-{candidate}"
            used_names.add(arcname)
            zf.write(src_path, arcname=arcname)
    return zip_path


def get_allowed_interview_filenames() -> Optional[Set[str]]:
    """
    Return the set of interview filenames the current user may look at sessions
    for, or None if the user is unrestricted (admins, developers, and users
    granted both ``access_user_info`` and ``access_sessions``).

    Non-privileged users are limited to the interviews listed under
    `assembly line: interview viewers:` in the configuration for one of the
    privileges they hold.
    """
    if can_access_user_sessions():
        return None
    allowed_filenames: Set[str] = set()
    interview_viewers = get_config("assembly line", {}).get("interview viewers", {})
    for privilege in user_privileges():
        allowed_filenames.update(interview_viewers.get(privilege, []))
    return allowed_filenames


def get_permitted_session_details(
    session_id: str, yaml_filename: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """
    Return `get_session_details()` for a session if the current user is allowed
    to view it, and None if the session doesn't exist or the user isn't allowed
    to see it.

    The interview filename is always resolved from the database rather than
    trusted from the caller, so an action argument can't be used to get around
    the interview allow-list.
    """
    try:
        session_details = get_session_details(session_id, yaml_filename=yaml_filename)
    except Exception:
        return None
    allowed_filenames = get_allowed_interview_filenames()
    if allowed_filenames is None:
        return session_details
    if session_details.get("filename") in allowed_filenames:
        return session_details
    log(
        f"get_permitted_session_details: user {user_info().id if user_logged_in() else 'anonymous'} "
        f"is not allowed to view session {session_id}"
    )
    return None


def get_session_file_for_download(
    session_id: str,
    file_id: Any,
    yaml_filename: Optional[str] = None,
    privileged: Optional[bool] = False,
) -> Optional[DAFile]:
    """
    Return a DAFile copy of one file belonging to the given session, suitable for
    `response(file=...)`, or None if the file isn't part of that session.

    The path comes from `get_files_associated_with_session()`, which has already
    resolved and verified it, so this serves exactly the files that were listed.
    """
    requested_file_id = str(file_id or "").strip()
    # `isdigit()` alone is True for non-decimal digits like "\u00b2", which `int()`
    # rejects, so check for ASCII digits before converting.
    if not (requested_file_id.isascii() and requested_file_id.isdigit()):
        return None
    for item in get_files_associated_with_session(
        session_id, yaml_filename=yaml_filename, privileged=privileged
    ):
        if int(item["file_id"]) != int(requested_file_id):
            continue
        the_file = DAFile()
        the_file.initialize(
            filename=item.get("filename") or f"file-{requested_file_id}"
        )
        the_file.copy_into(item["path"])
        if item.get("mimetype"):
            the_file.set_mimetype(item["mimetype"])
        the_file.commit()
        return the_file
    return None


def get_session_files_zip(
    session_id: str,
    yaml_filename: Optional[str] = None,
    privileged: Optional[bool] = False,
) -> Optional[DAFile]:
    """
    Return a DAFile ZIP of every file associated with a session, or None if the
    session has no files. The temporary ZIP written to disk is always removed.
    """
    zip_path = build_session_files_zip(
        session_id, yaml_filename=yaml_filename, privileged=privileged
    )
    if not zip_path:
        return None
    try:
        the_zip = DAFile()
        the_zip.initialize(
            filename=f"session-{secure_filename_unicode_ok(str(session_id))}-files.zip"
        )
        the_zip.copy_into(zip_path)
        the_zip.set_mimetype("application/zip")
        the_zip.commit()
    finally:
        try:
            os.unlink(zip_path)
        except OSError as err:
            log(f"get_session_files_zip: could not remove {zip_path}: {err}")
    return the_zip


def download_file_by_id(
    file_number: str,
    privileged: Optional[bool] = False,
    uids: Optional[List[Any]] = None,
    extension: Optional[str] = None,
    filename_override: Optional[str] = None,
    return_file_info: Optional[bool] = False,
):
    """Fetches a file by its ID and returns a Flask Response for downloading it.

    Args:
        file_number (str): Raw file ID (may contain non-digit characters).
        privileged (bool): Whether to perform an admin/advocate lookup. Defaults to False.
        uids (list, optional): List of session UIDs for scoping the lookup. Defaults to None.
        extension (str, optional): File extension to force (e.g. "pdf"). Defaults to None.
        filename_override (str, optional): Specific filename to serve (e.g. "report.docx"). Defaults to None.
        return_file_info (bool, optional): If True, return metadata needed for a
            `response(file=...)` call instead of a Flask response.

    Raises:
        FileNotFoundError: If no record or filesystem path exists for the given ID,
                           or the requested variant is missing on disk.

    Returns:
        Union[Response, Dict[str, Any]]: A Flask Response object from `send_file`, or file info dict.
    """
    # 1. Normalize to digits only
    number = re.sub(r"[^0-9]", "", str(file_number))
    if not number:
        raise FileNotFoundError(f"Invalid file ID: {file_number!r}")

    # 2. Lookup base info
    try:
        file_info = get_info_from_file_number(number, privileged=privileged, uids=uids)
    except Exception:
        raise FileNotFoundError(f"No record for file ID {number!r}")

    if "path" not in file_info and "fullpath" not in file_info:
        raise FileNotFoundError(f"No filesystem path for file ID {number!r}")

    base_path = file_info.get("path") or file_info.get("fullpath")
    extension_from_info = file_info.get("extension")
    default_fullpath = file_info.get("fullpath")
    if not default_fullpath and base_path and extension_from_info:
        default_fullpath = f"{base_path}.{extension_from_info}"

    # 3. Resolve which physical file to serve
    if extension:
        ext = secure_filename(extension)
        candidate = f"{base_path}.{ext}"
        if not os.path.isfile(candidate):
            raise FileNotFoundError(f"Extension variant not found: {candidate}")
        the_path = candidate
        _, mimetype = get_ext_and_mimetype(candidate)

    elif filename_override:
        safe_name = secure_filename_unicode_ok(filename_override)
        candidate = os.path.join(os.path.dirname(base_path), safe_name)
        if not os.path.isfile(candidate):
            raise FileNotFoundError(f"Filename variant not found: {candidate}")
        the_path = candidate
        _, mimetype = get_ext_and_mimetype(safe_name)

    else:
        the_path = default_fullpath or base_path
        mimetype = file_info.get("mimetype")

    # 4. Final sanity check
    if not os.path.isfile(the_path):
        raise FileNotFoundError(f"File not found on disk: {the_path}")

    if return_file_info:
        return {
            "file_id": int(number),
            "path": the_path,
            "mimetype": mimetype,
            "filename": os.path.basename(the_path),
        }

    # 5. Build and return the download response
    resp = send_file(the_path, mimetype=mimetype)
    resp.headers["Cache-Control"] = (
        "no-store, no-cache, must-revalidate, post-check=0, pre-check=0, max-age=0"
    )
    return resp


def dashboard_get_session_variables(session_id: str, filename: str):
    """
    Return the variables and steps for a given session ID and YAML filename in serializable dictionary format.
    """
    user_dict = get_session_variables(filename, session_id, secret=None, simplify=False)
    return serializable_dict(user_dict, include_internal=False)


def dashboard_find_session_filename(session_id: str) -> Optional[str]:
    """
    Return the filename for a saved interview session key, when it can be
    identified unambiguously.
    """
    session_id = str(session_id or "").strip()
    if not session_id:
        return None

    find_session_query = text("""
SELECT
    filename,
    MAX(modtime) AS modtime
FROM
    userdict
WHERE
    key = :session_id
GROUP BY
    filename
ORDER BY
    modtime DESC;
        """)
    with _get_db_session() as session:
        rows = list(session.execute(find_session_query, {"session_id": session_id}))

    if len(rows) == 1:
        return str(rows[0].filename)
    return None


class ALPackageInstaller(DAObject):
    """Methods and state for installing AssemblyLine."""

    def init(self, *pargs, **kwargs):
        super().init(*pargs, **kwargs)
        self.initializeAttribute("errors", ErrorList)

    def get_validated_github_username(self, access_token: str):
        """
        Given a valid GitHub `access_token`, returns the username associated with it.
        Otherwise, adds one or more errors to the installer.
        """
        self.errors.clear()  # Reset
        github = Github(access_token)
        github_user = github.get_user()
        try:
            # Ensure the token has the right permissions
            scopes = str(github_user.raw_headers["x-oauth-scopes"]).split(", ")
            if not "repo" in scopes and not "public_repo" in scopes:
                self.errors.appendObject(
                    template_name="github_permissions_error", scopes=scopes
                )
                return None
            else:
                return github_user.login
        except Exception as error:
            # GitHub doesn't recognize the token
            # github.GithubException.BadCredentialsException (401, 403) (specific exception not working)
            self.errors.appendObject(template_name="github_credentials_error")


class ErrorList(DAList):
    """Contains `ErrorLikeObject`s so they can be recognized by docassemble."""

    def init(self, *pargs, **kwargs):
        super().init(*pargs, **kwargs)
        self.object_type = ErrorLikeObject
        self.gathered = True


class ErrorLikeObject(DAObject):
    """
    An object with a `template_name` that identifies the DALazyTemplate that will
    show its error. It can contain any other attributes so its template can access them
    as needed. DAObject doesn't seem to be enough to allow template definition.
    """

    def init(self, *pargs, **kwargs):
        super().init(*pargs, **kwargs)
        # `unknown_error` can be a default template for unexpected errors to use
        self.template_name = kwargs.get("template_name", "unknown_error")


def install_fonts(the_font_files: DAFileList):
    """
    Install fonts to the server and restart both supervisor and unoconv.
    """
    # create the /var/www/.fonts directory if it doesn't exist
    if not os.path.exists("/var/www/.fonts"):
        os.makedirs("/var/www/.fonts")

    # save the DAFile to /var/www/.fonts
    for f in the_font_files:
        shutil.copyfile(
            f.path(), "/var/www/.fonts/" + werkzeug.utils.secure_filename(f.filename)
        )

    output = ""
    output += subprocess.run(
        ["fc-cache", "-f", "-v"], capture_output=True, text=True
    ).stdout
    output += subprocess.run(
        ["supervisorctl", "restart", "uwsgi"], capture_output=True, text=True
    ).stdout
    output += subprocess.run(
        ["supervisorctl", "start", "reset"], capture_output=True, text=True
    ).stdout
    if get_config("enable unoconv"):
        output += subprocess.run(
            ["supervisorctl", "-s", "http://localhost:9001", "restart", "unoconv"],
            capture_output=True,
            text=True,
        ).stdout

    return output


def list_installed_fonts():
    """
    List the fonts installed on the server.
    """
    fc_list = subprocess.run(["fc-list"], stdout=subprocess.PIPE, text=True)
    output = subprocess.run(
        ["sort"], input=fc_list.stdout, capture_output=True, text=True
    ).stdout
    return output


#  select userdict.filename, num_keys, userdictkeys.user_id, modtime, userdict.key from userdict natural join (select key, max(modtime) as modtime, count(key) as num_keys from userdict group by key) mostrecent left join userdictkeys on userdictkeys.key = userdict.key order by modtime desc;
# db.session.query

# From server.py
#  subq = db.session.query(db.func.max(UserDict.indexno).label('indexno'), UserDict.filename, UserDict.key).group_by(UserDict.filename, UserDict.key).subquery()
#  interview_query = db.session.query(UserDictKeys.user_id, UserDictKeys.temp_user_id, UserDictKeys.filename, UserDictKeys.key, UserDict.dictionary, UserDict.encrypted, UserModel.email).join(subq, and_(subq.c.filename == UserDictKeys.filename, subq.c.key == UserDictKeys.key)).join(UserDict, and_(UserDict.indexno == subq.c.indexno, UserDict.key == UserDictKeys.key, UserDict.filename == UserDictKeys.filename)).join(UserModel, UserModel.id == UserDictKeys.user_id).filter(UserDictKeys.user_id == user_id, UserDictKeys.filename == filename, UserDictKeys.key == session).group_by(UserModel.email, UserDictKeys.user_id, UserDictKeys.temp_user_id, UserDictKeys.filename, UserDictKeys.key, UserDict.dictionary, UserDict.encrypted, UserDictKeys.indexno).order_by(UserDictKeys.indexno)


def nicer_interview_filename(filename: str) -> str:
    """
    Given a filename like docassemble.playground10ALWeaver:data/questions/assembly_line.yml,
    return a less cluttered name like: playground10ALWeaver:assembly_line
    """
    filename_parts = filename.split(":")

    # Fixing the slicing for the first part of the filename
    if filename_parts[0].startswith("docassemble."):
        filename_parts[0] = filename_parts[0][len("docassemble.") :]

    # Check if there are two parts and modify the second part
    if len(filename_parts) > 1:
        if filename_parts[1].startswith("data/questions/"):
            filename_parts[1] = filename_parts[1][len("data/questions/") :]
        return f"{filename_parts[0]}:{filename_parts[1].replace('.yml', '')}"

    return filename_parts[0]


def make_usage_rows(
    current_interview_usage: Optional[Dict[int, List[Dict]]],
    nicer_fn: Callable[[str], str] = lambda x: x,
    limit: int = 10,
) -> List[Dict]:
    """Convert the nested `current_interview_usage` structure into a list of rows
    suitable for rendering in the template.

    Args:
        current_interview_usage: mapping of minute -> list of dicts with keys
            including 'filename', 'sessions', 'users'. Typically the output
            of `dashboard_session_activity`.
        nicer_fn: callable that receives a filename and returns a display title.
        limit: maximum number of rows to return (sorted by total recent sessions).

    Returns:
        A list of dicts with keys: filename, title, s_1, s_5, s_10, s_30, s_60,
        s_120, users, total
    """
    if not current_interview_usage:
        return []

    filenames = set()
    for items in current_interview_usage.values():
        for it in items:
            # tolerate malformed items
            fname = it.get("filename") if isinstance(it, dict) else None
            if fname:
                filenames.add(fname)

    rows: List[Dict] = []
    for fname in filenames:
        row = {"filename": fname, "title": nicer_fn(fname)}
        total = 0
        # Iterate over the registered minute windows instead of hardcoding them
        # Use sorted() to ensure a deterministic order
        for minute in sorted(current_interview_usage.keys()):
            found = next(
                (
                    i
                    for i in current_interview_usage.get(minute, [])
                    if i.get("filename") == fname
                ),
                None,
            )
            count = 0
            if found:
                try:
                    count = int(found.get("sessions", 0) or 0)
                except Exception:
                    count = 0
            row[f"s_{minute}"] = count
            total += count
        row["total"] = total
        # Use the largest available window (max key) so this
        # function adapts to the provided windows in current_interview_usage.
        largest_window = max(current_interview_usage.keys())
        # Use the largest available time window to provide a conservative
        # users count; change this heuristic here if another window is preferred.
        found_users_window = next(
            (
                i
                for i in current_interview_usage.get(largest_window, [])
                if i.get("filename") == fname
            ),
            None,
        )
        users = 0
        if found_users_window:
            try:
                users = int(found_users_window.get("users", 0) or 0)
            except Exception:
                users = 0
        row["users"] = users
        rows.append(row)

    rows = sorted(rows, key=lambda r: r["total"], reverse=True)[
        : int(limit) if limit else None
    ]
    return rows


def dashboard_session_activity(
    minutes_list=None, limit: int = 10, exclude_filenames=None
):
    """
    Return a dict mapping each minutes value to a list of top interviews by session starts
    during the last N minutes. Each list contains dicts with keys: filename, sessions, users, title.

    Args:
        minutes_list: time windows to report on (default: [1, 5, 10, 30, 60, 120])
        limit: max interviews per window (default: 10)
        exclude_filenames: list of exact filenames or package prefixes to exclude.
            By default, excludes docassemble.ALDashboard: and entries from
            get_config("assembly line",{}).get("interview list",{}).get("exclude from interview list")

    Example return value:
    {60: [{'filename': 'docassemble.foo:data/questions/x.yml', 'sessions': 12, 'users': 9, 'title': 'foo:x'}, ...], ...}
    """
    if minutes_list is None:
        minutes_list = [1, 5, 10, 30, 60, 120]

    # Build exclude set from config + defaults
    exclude_set = set(exclude_filenames or [])
    exclude_set.add("docassemble.ALDashboard:")
    config_excludes = (
        get_config("assembly line", {})
        .get("interview list", {})
        .get("exclude from interview list", [])
    )
    if config_excludes:
        exclude_set.update(config_excludes)
    exclude_prefixes = tuple(excl for excl in exclude_set if excl.endswith(":"))
    exclude_exact = {excl for excl in exclude_set if not excl.endswith(":")}

    # There is no index on modtime. Use the primary key to bound the candidate
    # scan, then use the (key, filename) index to check each candidate's full
    # history. Query the largest window once and split the results below.
    query = text("""
SELECT candidate.key, candidate.filename, history.starttime, userdictkeys.user_id
FROM (
    SELECT DISTINCT key, filename
    FROM (
        SELECT key, filename, modtime
        FROM userdict
        ORDER BY indexno DESC
        LIMIT 25000
    ) recent
    WHERE modtime >= :cutoff
) candidate
CROSS JOIN LATERAL (
    SELECT MIN(modtime) AS starttime
    FROM userdict
    WHERE userdict.key = candidate.key AND userdict.filename = candidate.filename
) history
LEFT JOIN userdictkeys
    ON userdictkeys.key = candidate.key AND userdictkeys.filename = candidate.filename
WHERE history.starttime >= :cutoff
    """)
    now = datetime.utcnow()
    largest = max((int(m) for m in minutes_list), default=0)
    with _get_db_session() as session:
        rows = session.execute(
            query, {"cutoff": now - timedelta(minutes=largest)}
        ).all()

    sessions: Dict[Tuple[str, str], Tuple[datetime, Set[int]]] = {}
    for key, filename, starttime, user_id in rows:
        if not filename or filename in exclude_exact:
            continue
        if filename.startswith(exclude_prefixes):
            continue
        users = sessions.setdefault((key, filename), (starttime, set()))[1]
        if user_id is not None:
            users.add(user_id)

    results = {}
    for m in minutes_list:
        cutoff = now - timedelta(minutes=int(m))
        per_file: Dict[str, List[Set[int]]] = {}
        for (key, filename), (starttime, users) in sessions.items():
            if starttime >= cutoff:
                per_file.setdefault(filename, []).append(users)
        top = sorted(per_file.items(), key=lambda item: len(item[1]), reverse=True)
        results[int(m)] = [
            {
                "filename": filename,
                "sessions": len(user_sets),
                "users": len(set().union(*user_sets)),
                "title": nicer_interview_filename(filename),
            }
            for filename, user_sets in top[: int(limit)]
        ]
    return results


def get_recent_interview_start_rows() -> list[dict] | None:
    """Build the menu heatmap, or report unavailable without hiding the menu."""
    try:
        activity = dashboard_session_activity()
    except SQLAlchemyError as exc:
        log(f"ALDashboard: recent interview starts unavailable ({type(exc).__name__})")
        return None
    return compute_heatmap_styles(make_usage_rows(activity, nicer_interview_filename))


# Keep core's Redis host, database, credentials and TLS settings, but don't
# change the pool shared by docassemble's other request handlers.
_PRESENCE_SNAPSHOT_KEY = "da:aldashboard:live-presence:v1"
_PRESENCE_SNAPSHOT_TTL = 30
_presence_redis = Redis(
    connection_pool=ConnectionPool(
        connection_class=r.connection_pool.connection_class,
        **{
            **r.connection_pool.connection_kwargs,
            "socket_connect_timeout": 2,
            "socket_timeout": 2,
        },
    )
)


def live_presence() -> list[dict[str, Any]] | None:
    """Return recent browser check-ins, one row per (session, interview).

    This is not a measure of typing or page advances. ``last_saved`` is the
    latest saved session state in UTC, independent of the browser check-in.
    A missing HTML or saved state record leaves its metadata unknown. Return
    None (not an empty list) if the snapshot cannot be collected.
    """
    sessions: dict[tuple[str, str], dict[str, Any]] = {}
    try:
        # Never read the pickled da:session values. Match the full user suffix
        # so colons in an interview filename are preserved.
        keys = _presence_redis.scan_iter(match="da:session:uid:*", count=1000)
        while batch := list(islice(keys, 100)):
            records = []
            html_keys = []
            for raw_key in batch:
                try:
                    key = raw_key.decode() if isinstance(raw_key, bytes) else raw_key
                except UnicodeDecodeError:
                    continue
                match = re.fullmatch(
                    r"da:session:uid:([^:]+):i:(.+):userid:t?[0-9]+", key
                )
                if not match:
                    continue
                session_id, filename = match.groups()
                if filename.startswith("docassemble.ALDashboard:"):
                    continue
                records.append((key, session_id, filename))
                html_keys.append("da:html:" + key[len("da:session:") :])
            if not records:
                continue
            with _presence_redis.pipeline(transaction=False) as pipe:
                pipe.mget(html_keys)
                for key, _, _ in records:
                    pipe.exists(key)
                metadata, *present = pipe.execute()
            for (_, session_id, filename), raw_html, exists in zip(
                records, metadata, present
            ):
                if not exists:  # The check-in key may have expired since SCAN.
                    continue
                row = sessions.setdefault(
                    (session_id, filename),
                    {
                        "filename": filename,
                        "title": None,
                        "steps": None,
                        "last_saved": None,
                    },
                )
                if raw_html is None:
                    continue
                try:
                    page = json.loads(raw_html)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(page, dict):
                    continue
                title, steps = page.get("browser_title"), page.get("steps")
                if row["title"] is None and isinstance(title, str) and title.strip():
                    row["title"] = title
                if row["steps"] is None and type(steps) is int:
                    row["steps"] = steps

        # Interviews can override the default, so always report observed
        # check-ins. An empty scan is inconclusive when the default is off or
        # checks can be spaced at least as far apart as core's 60s key TTL.
        if not sessions and not 0 < int(get_config("checkin interval", 6000)) < 60_000:
            return None

        if sessions:
            pairs = iter(sessions)
            with _get_db_session() as session:
                while pair_batch := list(islice(pairs, 100)):
                    query = (
                        select(
                            UserDict.key, UserDict.filename, func.max(UserDict.modtime)
                        )
                        .where(tuple_(UserDict.key, UserDict.filename).in_(pair_batch))
                        .group_by(UserDict.key, UserDict.filename)
                    )
                    for session_id, filename, modtime in session.execute(query):
                        if modtime is not None:
                            sessions[session_id, filename]["last_saved"] = (
                                modtime.replace(tzinfo=timezone.utc).isoformat()
                            )
    except (RedisError, SQLAlchemyError) as exc:
        log(f"ALDashboard: live interview presence unavailable ({type(exc).__name__})")
        return None

    rows = []
    for pair in sorted(sessions, key=lambda item: (item[1], item[0])):
        row = sessions[pair]
        row["title"] = row["title"] or row["filename"]
        rows.append(row)
    return rows


def browser_presence_snapshot() -> dict[str, Any] | None:
    """Reuse a complete dashboard snapshot across web workers for 30 seconds."""
    try:
        cached = _presence_redis.get(_PRESENCE_SNAPSHOT_KEY)
        if cached is not None:
            return json.loads(cached)

        # Serialize cache misses across workers. Don't queue a dashboard
        # request indefinitely behind a slow scan.
        with _presence_redis.lock(
            _PRESENCE_SNAPSHOT_KEY + ":lock", timeout=60, blocking_timeout=1
        ):
            cached = _presence_redis.get(_PRESENCE_SNAPSHOT_KEY)
            if cached is not None:
                return json.loads(cached)
            sessions = live_presence()
            if sessions is None:
                return None
            snapshot = {"snapshot_at": int(time.time()), "sessions": sessions}
            _presence_redis.set(
                _PRESENCE_SNAPSHOT_KEY,
                json.dumps(snapshot),
                ex=_PRESENCE_SNAPSHOT_TTL,
                nx=True,
            )
            return snapshot
    except (RedisError, ValueError) as exc:
        log(f"ALDashboard: browser presence snapshot unavailable ({type(exc).__name__})")
        return None


def compute_heatmap_styles(rows, windows: Optional[tuple] = None):
    """Add inline styles for a log-scaled heatmap to each row dict."""

    if not rows:
        return rows

    time_windows = windows or (1, 5, 10, 30, 60, 120)
    min_alpha = 0.15
    max_alpha = 0.95  # visually "full" red but still readable with black text
    text_color = "black"

    def safe_int(value) -> int:
        try:
            return int(value or 0)
        except Exception:
            return 0

    # Use a single maximum so every cell shares the same color scale.
    max_activity = 0
    for row in rows:
        max_activity = max(max_activity, safe_int(row.get("users", 0)))
        for minutes in time_windows:
            max_activity = max(max_activity, safe_int(row.get(f"s_{minutes}", 0)))

    log_denominator = math.log10(max_activity + 1) if max_activity > 0 else 1.0

    def compute_alpha(count: int) -> float:
        """Return opacity between min_alpha and max_alpha on a log scale."""
        if max_activity <= 0:
            normalized = 0.0
        else:
            normalized = math.log10(count + 1) / log_denominator
        return min_alpha + (max_alpha - min_alpha) * normalized

    def build_style(count: int) -> str:
        alpha = compute_alpha(count)
        return f"background-color: rgba(255,0,0,{alpha:.3f}); color: {text_color}"

    for row in rows:
        for minutes in time_windows:
            count = safe_int(row.get(f"s_{minutes}", 0))
            row[f"text_color_{minutes}"] = text_color
            row[f"style_attr_{minutes}"] = build_style(count)

        user_count = safe_int(row.get("users", 0))
        row["text_color_users"] = text_color
        row["style_attr_users"] = build_style(user_count)

    return rows


def list_question_files_in_package(package_name: str) -> Optional[List[str]]:
    """
    List all the files in the 'data/questions' directory of a package.

    Args:
        package_name (str): The name of the package to list files from.

    Returns:
        List[str]: A list of filenames in the 'data/questions' directory of the package.
    """
    try:
        # Locate the directory within the package
        ref = importlib.resources.files(package_name) / "data" / "questions"
        with importlib.resources.as_file(ref) as directory_path:
            # List all files in the directory
            if os.path.isdir(directory_path):
                files = os.listdir(directory_path)
                # Filter out directories, only keep files
                files = [
                    f for f in files if os.path.isfile(os.path.join(directory_path, f))
                ]
                return files
            else:
                return []
    except Exception as e:
        log(f"An error occurred with package '{package_name}': {e}")
        return []


def list_question_files_in_docassemble_packages():
    """
    List all the files in the 'data/questions' directory of all docassemble packages.

    Returns:
        Dict[str, List[str]]: A dictionary where the keys are package names and the values are lists of filenames in the 'data/questions' directory of the package.
    """
    packages = get_package_info()[
        0
    ]  # get_package_info returns a tuple, the packages are in index 0

    filtered_packages = [
        pkg for pkg in packages if pkg.package.name.startswith("docassemble.")
    ]

    result = {}

    # Iterate over each filtered package and list files in 'data/questions'
    for package in filtered_packages:
        package_name = package.package.name

        files = list_question_files_in_package(package_name)
        if files:
            result[package_name] = files

    return result


def increment_index_value(by: int = 5000, index_name: str = "uploads_indexno_seq"):
    """
    Increment the file index value in the database by a specified amount.

    Args:
        by (int): The amount to increment the file index value by. Defaults to 5000.
        index_name (str): The name of the sequence to increment. Defaults to "uploads_indexno_seq".
    """
    with _db_session_scope() as session:
        session.execute(
            text(f"SELECT setval(:index_name, nextval(:index_name) + :by);"),
            {"by": by, "index_name": index_name},
        )


def get_current_index_value() -> int:
    """Get the current value of the file index sequence.

    Returns:
        int: The current value of the file index sequence.
    """
    with _get_db_session() as session:
        query = session.execute(text("SELECT last_value FROM uploads_indexno_seq"))
        return query.fetchone()[0]


def get_latest_s3_folder(prefix: str = "files/") -> Optional[int]:
    """
    Return the highest integer “folder” that exists directly under *prefix*,
    or None if there are no numeric folders at all.

    • Uses the S3 LIST paginator, so it works for any number of prefixes.
    • Ignores non‑numeric folder names (e.g. files/tmp/, files/images/, …).
    • Requires only read permission for ListObjectsV2.

    Example return value: 45237
    """
    cloud = DACloudStorage()  # your Docassemble wrapper
    client, bucket = cloud.client, cloud.bucket_name

    highest = None
    paginator = client.get_paginator("list_objects_v2")

    for page in paginator.paginate(
        Bucket=bucket,
        Prefix=prefix,
        Delimiter="/",  # ask S3 to give us one prefix per “folder”
    ):
        for cp in page.get("CommonPrefixes", []):
            # strip the leading prefix (“files/”) and trailing “/”
            name = cp["Prefix"][len(prefix) : -1]
            if name.isdigit():
                n = int(name)
                if highest is None or n > highest:
                    highest = n

    return highest
