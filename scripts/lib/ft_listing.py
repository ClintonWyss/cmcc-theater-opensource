"""Read a complete, stable OpenList directory before making media decisions.

A failed/missing directory is unknown, never an empty successful listing.  This
module performs no cloud writes and never persists credentials or signed URLs.
"""
import time


class IncompleteListing(RuntimeError):
    pass


def list_directory_complete(client, path, *, timeout=45, per_page=1000,
                            refresh=True, max_entries=100000):
    if not isinstance(path, str) or not path.startswith("/139/家庭影院/"):
        raise ValueError("directory outside media library")
    if any(p in (".", "..") for p in path.split("/")):
        raise ValueError("noncanonical directory")
    deadline = time.monotonic() + max(0, float(timeout))
    found = []
    names = set()
    expected_total = None
    page = 1
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("complete directory listing deadline")
        response = client.fs_list(path, page=page, per_page=per_page,
                                  refresh=bool(refresh and page == 1), timeout=remaining)
        if not isinstance(response, dict) or response.get("code") != 200:
            raise IncompleteListing("directory unavailable")
        data = response.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("content"), list):
            raise IncompleteListing("invalid directory body")
        raw_total = data.get("total")
        if isinstance(raw_total, bool) or not str(raw_total).isdigit():
            raise IncompleteListing("missing or invalid directory total")
        total = int(raw_total)
        if total > max_entries:
            raise IncompleteListing("directory exceeds safety bound")
        if expected_total is None:
            expected_total = total
        elif total != expected_total:
            raise IncompleteListing("directory changed during pagination")
        items = data["content"]
        if len(items) > per_page or len(found) + len(items) > total:
            raise IncompleteListing("directory total mismatch")
        for item in items:
            if not isinstance(item, dict):
                raise IncompleteListing("invalid directory entry")
            name = item.get("name")
            if (not isinstance(name, str) or not name or name in (".", "..")
                    or "/" in name or "\x00" in name
                    or not isinstance(item.get("is_dir"), bool)):
                raise IncompleteListing("invalid directory identity")
            if name in names:
                raise IncompleteListing("duplicate entry or repeated directory page")
            names.add(name)
            found.append(item)
        if len(found) == expected_total:
            return found
        if not items:
            raise IncompleteListing("truncated directory pagination")
        page += 1
