from teatree.types import RawAPIDict


def merger_login(merge_request: RawAPIDict) -> str:
    for key in ("merge_user", "merged_by"):
        user = merge_request.get(key)
        login = user.get("username") if isinstance(user, dict) else None
        if isinstance(login, str) and login.strip():
            return login.strip()
    return ""
