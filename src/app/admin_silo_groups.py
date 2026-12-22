"""Admin page: Silo access groups, their libraries and their members.

Everything goes through the saved Silo manager login. Libraries the
organization cannot use (disabled) are never shown; a group that already
has some keeps them when it is changed here.
"""

from django.contrib import admin, messages
from django.core.cache import cache
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import reverse

from app.admin_onboarding import GROUPS_KEY
from integrations import silo_org
from users.models import SiloManagerLogin, SiloPersonalLibraries

ACTIONS = ("create", "update", "delete", "move", "move_many")


def groups_view(request):
    """List, add, change and delete Silo access groups and move members."""
    if request.method == "POST":
        action = request.POST.get("action")
        if action in ACTIONS:
            try:
                with silo_org.OrgSession() as org:
                    messages.success(request, _apply(org, action, request.POST))
            except silo_org.OrgError as error:
                messages.error(request, str(error))
            cache.delete(GROUPS_KEY)
        anchor = request.POST.get("group_id") or ""
        return redirect(
            request.path + (f"#group-{anchor}" if anchor else ""),
        )

    context = {
        **admin.site.each_context(request),
        "title": "Silo-grupper",
        "manager": SiloManagerLogin.current(),
        "error": "",
        "groups": [],
        "libraries": [],
    }
    if context["manager"]:
        try:
            with silo_org.OrgSession() as org:
                context.update(_page_data(org))
        except silo_org.OrgError as error:
            context["error"] = str(error)
    return TemplateResponse(request, "admin/silotrack_silo_groups.html", context)


def _page_data(org):
    libraries = org.libraries()
    enabled = {lib["id"]: lib for lib in libraries}
    groups = org.groups()
    people = org.people()

    profiles = []
    for person in people:
        who = person.get("display_name") or person.get("email") or person["account_id"]
        for profile in person.get("profiles") or []:
            profiles.append(
                {
                    "account_id": person["account_id"],
                    "profile_id": profile["id"],
                    "person": who,
                    "email": person.get("email") or "",
                    "profile": profile.get("name") or "",
                    "group_id": profile.get("group_id"),
                    "status": person.get("status") or "",
                },
            )
    profiles.sort(key=lambda p: (p["person"].lower(), p["profile"].lower()))

    personal = [g for g in groups if silo_org.is_personal(g)]
    groups = [g for g in groups if not silo_org.is_personal(g)]
    rows = []
    for group in groups:
        ids = group.get("library_ids")
        members = [p for p in profiles if p["group_id"] == group["id"]]
        rows.append(
            {
                "group": group,
                "all_libraries": ids is None,
                # Only enabled libraries are ever shown
                "library_ids": [i for i in (ids or []) if i in enabled],
                "libraries": [enabled[i] for i in (ids or []) if i in enabled],
                "members": members,
                "others": [p for p in profiles if p["group_id"] != group["id"]],
            },
        )
    return {
        "groups": rows,
        "libraries": libraries,
        "group_choices": [{"id": g["id"], "name": g.get("name", "")} for g in groups],
        "ungrouped": [p for p in profiles if not p["group_id"]],
        "personal_groups": [
            {
                "group": group,
                "all_libraries": group.get("library_ids") is None,
                "libraries": [
                    enabled[i] for i in (group.get("library_ids") or []) if i in enabled
                ],
                "members": [p for p in profiles if p["group_id"] == group["id"]],
            }
            for group in personal
        ],
        "personal": {
            p["account_id"]
            for g in personal
            for p in profiles
            if p["group_id"] == g["id"]
        },
    }


def _chosen_libraries(org, group, post):
    """The library list to send: None for all, else chosen plus hidden ones kept."""
    if post.get("all_libraries") == "on":
        return None
    enabled = {lib["id"] for lib in org.libraries()}
    chosen = [i for i in post.getlist("library_ids") if i in enabled]
    kept = [i for i in (group or {}).get("library_ids") or [] if i not in enabled]
    return chosen + kept


def _apply(org, action, post):
    """Carry out one change; return the message to show."""
    if action == "create":
        name = post.get("name", "").strip()
        if not name:
            raise silo_org.OrgError("Giv gruppen et navn.")
        org.create_group(
            name,
            post.get("description", "").strip(),
            _chosen_libraries(org, None, post),
        )
        return f"Gruppen {name} er oprettet."

    group_id = post.get("group_id", "")
    if action == "move_many":
        target = post.get("target_group_id", "")
        chosen = [
            value.split("|", 1) for value in post.getlist("profiles") if "|" in value
        ]
        if not chosen:
            raise silo_org.OrgError("Vælg mindst én profil at flytte.")
        group = org.group(target)
        if group is None:
            raise silo_org.OrgError("Gruppen findes ikke længere i Silo.")
        for account_id, profile_id in chosen:
            org.set_profile_group(account_id, profile_id, target)
        count = len(chosen)
        return f"{count} profil{'er' if count != 1 else ''} flyttet til {group.get('name')}."
    if action == "move":
        target = post.get("target_group_id") or group_id
        org.set_profile_group(post.get("account_id"), post.get("profile_id"), target)
        group = org.group(target)
        return f"Flyttet til {group.get('name') if group else 'gruppen'}."

    group = org.group(group_id)
    if group is None:
        raise silo_org.OrgError("Gruppen findes ikke længere i Silo.")
    if action == "delete":
        org.delete_group(group_id)
        return f"Gruppen {group.get('name')} er slettet."
    name = post.get("name", "").strip() or group.get("name", "")
    org.update_group(
        group,
        name,
        post.get("description", "").strip(),
        _chosen_libraries(org, group, post),
    )
    return f"Gruppen {name} er gemt."


def person_view(request, account_id):
    """Choose one person's own libraries, or let them follow their group."""
    page = reverse("admin:silotrack_silo_person", args=[account_id])
    account_id = str(account_id)
    record = SiloPersonalLibraries.objects.filter(account_id=account_id).first()
    if request.method == "POST":
        try:
            with silo_org.OrgSession() as org:
                _change_person(request, org, account_id, record)
        except silo_org.OrgError as error:
            messages.error(request, str(error))
        cache.delete(GROUPS_KEY)
        return redirect(page)

    context = {
        **admin.site.each_context(request),
        "title": "Biblioteker for én person",
        "manager": SiloManagerLogin.current(),
        "record": record,
        "error": "",
    }
    if context["manager"]:
        try:
            with silo_org.OrgSession() as org:
                person = org.person(account_id)
                libraries = org.libraries()
                groups = {g["id"]: g for g in org.groups()}
                own_group = org.personal_group(account_id)
        except silo_org.OrgError as error:
            context["error"] = str(error)
        else:
            context.update(_person_data(person, libraries, groups, own_group, record))
    return TemplateResponse(request, "admin/silotrack_silo_person.html", context)


def _change_person(request, org, account_id, record):
    person = org.person(account_id)
    if not person:
        raise silo_org.OrgError("Personen findes ikke i Silo.")
    person["account_id"] = account_id
    if request.POST.get("action") == "reset":
        org.reset_person_libraries(person, record.previous_groups if record else None)
        SiloPersonalLibraries.objects.filter(account_id=account_id).delete()
        messages.success(request, "Personen følger sin gruppes biblioteker igen.")
        return
    enabled = {lib["id"] for lib in org.libraries()}
    if request.POST.get("all_libraries") == "on":
        chosen = None
    else:
        chosen = [i for i in request.POST.getlist("library_ids") if i in enabled]
        # Keep disabled ones the person already had; they are never shown
        own_group = org.personal_group(account_id)
        chosen += [
            i for i in ((own_group or {}).get("library_ids") or []) if i not in enabled
        ]
    previous = org.set_person_libraries(person, chosen)
    defaults = {
        "email": person.get("email") or "",
        "library_ids": chosen,
        "applied_by": request.user,
    }
    if previous:
        defaults["previous_groups"] = previous
    SiloPersonalLibraries.objects.update_or_create(
        account_id=account_id, defaults=defaults
    )
    messages.success(request, "Personens egne biblioteker er gemt i Silo.")


def _person_data(person, libraries, groups, own_group, record):
    enabled = {lib["id"]: lib for lib in libraries}
    previous = (record.previous_groups if record else {}) or {}
    profile_groups = []
    for profile in person.get("profiles") or []:
        group_id = str(profile.get("group_id"))
        # A profile in its own group shows the group it came from
        if own_group and group_id == own_group["id"]:
            group_id = previous.get(str(profile["id"])) or ""
        group = groups.get(group_id)
        ids = (group or {}).get("library_ids")
        profile_groups.append(
            {
                "profile": profile.get("name") or "",
                "group": (group or {}).get("name") or "",
                "all": group is not None and ids is None,
                "libraries": [enabled[i] for i in ids or [] if i in enabled],
            },
        )
    own = own_group.get("library_ids") if own_group else None
    return {
        "person": person,
        "libraries": libraries,
        "profile_groups": profile_groups,
        "own_group": own_group,
        "has_own": own_group is not None,
        "own_all": own_group is not None and own is None,
        "own_ids": [i for i in own or [] if i in enabled],
        "own_libraries": [enabled[i] for i in own or [] if i in enabled],
    }
