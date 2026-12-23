"""
Pre-generate the API schema cache so that it is shipped inside the image.

On the first schema import SchemaReader parses the entire HOCON schema (a few MB
of service files) and caches the result in _cache.json next to them. The cache
belongs to the container file system but its generation is guarded by a cluster
wide Redis lock, so on every image rollout each of the freshly created
containers pays the parse one after another, with the gunicorn workers queued
on the lock. A cache baked into the image keeps all of them on the fast path.

The cache structure is defined by SchemaReader.get_schema() in
apiserver/schema/schema_reader.py and should be kept in step with it. That
module can not be imported here since it pulls in apiserver.sync that connects
to Redis on import and there is no Redis during the image build.

The reader trusts the cache as long as it is newer than every service file and
lists the same services. It does not notice a change in how the files are
parsed, nor a service file replaced by one with an older mtime (for example by
an overlay or a mount). In those cases delete _cache.json or regenerate it.
"""

import json
from pathlib import Path
from typing import Optional

from pyhocon import ConfigFactory

_schema_root = Path(__file__).resolve().parent / "schema" / "services"
_cache_name = "_cache.json"
_api_defaults_name = "_api_defaults.conf"


def _read_conf(path: Path) -> dict:
    return ConfigFactory.parse_file(path).as_plain_ordered_dict()


def generate_cache(
    root: Path = _schema_root, cache_path: Optional[Path] = None
) -> Path:
    """
    Parse the service files under the passed schema root and store the parsed
    schema in the cache file (by default _cache.json under the root).
    Return the path of the written cache
    """
    services = {
        path.stem: _read_conf(path)
        for path in root.glob("*.conf")
        if not path.name.startswith("_")
    }
    cache_path = cache_path or root / _cache_name
    cache_path.write_text(
        json.dumps(
            dict(
                services_names=list(services),
                services=services,
                api_defaults=_read_conf(root / _api_defaults_name),
            )
        )
    )
    return cache_path


def main():
    cache_path = generate_cache()
    print(f"Generated {cache_path} ({cache_path.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
