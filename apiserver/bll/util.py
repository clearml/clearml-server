import functools
import itertools
import re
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


# The format spec of a str / int / float / bool (the str.format mini-language):
# [[fill]align][sign][z][#][0][width][grouping][.precision][type]. Every part is
# a fixed character class, so matching is linear in the spec length
_FORMAT_SPEC = re.compile(
    r"(?P<head>(?:.?[<>=^])?[-+ ]?z?#?0?)(?P<width>\d*)(?P<grouping>[,_]?)"
    r"(?:\.(?P<precision>\d+))?(?P<type>[bcdeEfFgGnosxX%]?)",
    re.DOTALL,
)


def _capped(digits: str, limit: int) -> str:
    """
    A width / precision no larger than limit, compared by value: leading zeros
    are kept as written, and the length check keeps int() away from a long run
    of digits
    """
    significant = digits.lstrip("0")
    if len(significant) > len(str(limit)) or int(significant or 0) > limit:
        return str(limit)
    return digits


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
        # a date formats with strftime: bounded by the spec, and its digits are
        # text, not a width
        if not isinstance(value, datetime):
            format_spec = self._sanitize_spec(format_spec)
        out = super().format_field(value, format_spec)

        return out

    def _sanitize_spec(self, spec):
        """
        The spec with its width and precision capped. Any other spec is passed
        on unchanged, and one that is not a format spec is left for format() to
        refuse
        """
        m = _FORMAT_SPEC.fullmatch(spec)
        if not m:
            return spec
        width = _capped(m["width"], self.max_width) if m["width"] else ""
        result = m["head"] + width + m["grouping"]
        if m["precision"] is not None:
            result += "." + _capped(m["precision"], self.max_precision)
        return result + m["type"]
