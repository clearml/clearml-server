import inspect

from .dictable import Dictable


class Identity(Dictable):
    _known_fields = None

    def __init__(self, user, company, role, user_name=None, company_name=None):
        self._user = user
        self._company = company
        self._role = role
        self._user_name = user_name
        self._company_name = company_name
        # the fields of a decoded token that this version does not know (see from_dict)
        self._extra = {}

    @property
    def user(self):
        return self._user

    @property
    def company(self):
        return self._company

    @property
    def role(self):
        return self._role

    @property
    def user_name(self):
        return self._user_name

    @property
    def company_name(self):
        return self._company_name

    @classmethod
    def _get_known_fields(cls) -> frozenset:
        if cls._known_fields is None:
            params = inspect.signature(cls.__init__).parameters
            cls._known_fields = frozenset(params) - {"self"}
        return cls._known_fields

    @classmethod
    def from_dict(cls, d: dict) -> "Identity":
        """
        Build the identity of a decoded token. The fields that this version
        does not know (added by a newer version) do not fail the token: they
        are kept as is and written back by to_dict. They are not enforced, and
        the tokens that this version derives from the identity (auth.login
        etc.) do not carry them: a new restriction field fails open on the
        versions that do not know it.
        Code that builds an identity by itself calls the constructor, which
        stays strict
        """
        known_fields = cls._get_known_fields()
        identity = cls(**{k: v for k, v in d.items() if k in known_fields})
        identity._extra = {k: v for k, v in d.items() if k not in known_fields}
        return identity

    def to_dict(self, **extra):
        return super(Identity, self).to_dict(**{**self._extra, **extra})
