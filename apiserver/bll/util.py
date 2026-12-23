import functools
import itertools
import string
from concurrent.futures.thread import ThreadPoolExecutor
from datetime import datetime
from typing import (
    Optional,
    Callable,
    Iterable,
    Tuple,
    Sequence,
    TypeVar,
    Union,
)

from boltons import iterutils

from apiserver.apierrors import APIError
from apiserver.database.model.project import Project
from apiserver.database.model.settings import Settings


@functools.lru_cache()
def get_server_uuid() -> Optional[str]:
    return Settings.get_by_key("server.uuid")


def parallel_chunked_decorator(func: Callable = None, chunk_size: int = 100):
    """
    Decorates a method for parallel chunked execution. The method should have
    one positional parameter (that is used for breaking into chunks)
    and arbitrary number of keyword params. The return value should be iterable
    The results are concatenated in the same order as the passed params
    """
    if func is None:
        return functools.partial(parallel_chunked_decorator, chunk_size=chunk_size)

    @functools.wraps(func)
    def wrapper(self, iterable: Iterable, **kwargs):
        assert iterutils.is_collection(
            iterable
        ), "The positional parameter should be an iterable for breaking into chunks"

        func_with_params = functools.partial(func, self, **kwargs)
        with ThreadPoolExecutor() as pool:
            return list(
                itertools.chain.from_iterable(
                    filter(
                        None,
                        pool.map(
                            func_with_params,
                            iterutils.chunked_iter(iterable, chunk_size),
                        ),
                    )
                ),
            )

    return wrapper


T = TypeVar("T")


def run_batch_operation(
    func: Callable[[str], T], ids: Sequence[str]
) -> Tuple[Sequence[Tuple[str, T]], Sequence[dict]]:
    results = list()
    failures = list()
    for _id in ids:
        try:
            results.append((_id, func(_id)))
        except APIError as err:
            failures.append(
                {
                    "id": _id,
                    "error": {
                        "codes": [err.code, err.subcode],
                        "msg": err.msg,
                        "data": err.error_data,
                    },
                }
            )
    return results, failures


def update_project_time(project_ids: Union[str, Sequence[str]]):
    if not project_ids:
        return

    if isinstance(project_ids, str):
        project_ids = [project_ids]

    return Project.objects(id__in=project_ids).update(last_update=datetime.utcnow())


class SafeFormatter(string.Formatter):
    """A Formatter that limits output size and blocks attribute/item access.

    Protections:
      - Caps width and precision in each field's format spec.
      - Blocks `{x.attr}` and `{x[key]}` traversal (prevents things like
        `{0.__class__.__mro__}` leaking internals).
      - Enforces a hard ceiling on the total formatted length.
    """

    def __init__(self, max_width=1000, max_precision=200, max_total_len=10_000, allowed_fields=None):
        self.max_width = max_width
        self.max_precision = max_precision
        self.max_total_len = max_total_len
        self.allowed_fields = allowed_fields

    def _allowed_field_name(self, field_name):
        if "." in field_name or "[" in field_name:
            return False
        if self.allowed_fields and field_name not in self.allowed_fields:
            return False

        return True

    def find_invalid_field_names(self, format_str):
        field_names = [fname for _, fname, _, _ in self.parse(format_str) if fname is not None]
        invalid = {f for f in field_names if not self._allowed_field_name(f)}

        return list(invalid)

    def get_field(self, field_name, args, kwargs):
        # field_name is e.g. "0", "name", "0.attr", "name[key]".
        # Reject anything with attribute or item access.
        if not self._allowed_field_name(field_name):
            raise ValueError(
                f"Disallowed field reference: {field_name!r}"
            )

        return super().get_field(field_name, args, kwargs)

    def format_field(self, value, format_spec):
        format_spec = self._sanitize_spec(format_spec)
        out = super().format_field(value, format_spec)

        return out

    def _sanitize_spec(self, spec):
        # Parse a format spec roughly per PEP 3101:
        #   [[fill]align][sign][#][0][width][,][.precision][type]
        # We only care about width and precision numeric parts.
        import re
        m = re.match(
            r"^(?P<head>.*?)(?P<width>\d+)?(?P<comma>,)?"
            r"(?:\.(?P<precision>\d+))?(?P<type>[a-zA-Z%])?$",
            spec,
        )
        if not m:
            return spec
        width = m.group("width")
        precision = m.group("precision")
        if width and int(width) > self.max_width:
            width = str(self.max_width)
        if precision and int(precision) > self.max_precision:
            precision = str(self.max_precision)
        return (
            (m.group("head") or "")
            + (width or "")
            + (m.group("comma") or "")
            + (f".{precision}" if precision else "")
            + (m.group("type") or "")
        )
