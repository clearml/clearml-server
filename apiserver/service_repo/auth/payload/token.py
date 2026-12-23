from uuid import uuid4

import jwt

from datetime import datetime, timedelta
from typing import Optional

from apiserver.apierrors import errors
from apiserver.config_repo import config
from apiserver.database.model.auth import Role

from .auth_type import AuthType
from .payload import Payload

log = config.logger(__file__)

# set by the server on startup, see init_token_secret. Not read from the config here:
# importing this module must not need the database
_token_secret: Optional[str] = None


def set_token_secret(secret: str):
    global _token_secret
    _token_secret = secret


def get_token_secret() -> str:
    """
    The key that signs and verifies the tokens. A process that did not set it (the
    async delete service, the command line tools) resolves it on the first use
    """
    if _token_secret:
        return _token_secret

    from apiserver.mongo.initialize.token_secret import resolve_token_secret

    secret, cacheable = resolve_token_secret()
    if cacheable:
        set_token_secret(secret)
    return secret


class Token(Payload):
    default_expiration_sec = config.get("apiserver.auth.default_expiration_sec")

    def __init__(
        self,
        exp=None,
        iat=None,
        nbf=None,
        env=None,
        identity=None,
        session_id=None,
        entities=None,
        **_,
    ):
        super(Token, self).__init__(
            AuthType.bearer_token, identity=identity, entities=entities
        )
        self.exp = exp
        self.iat = iat
        self.nbf = nbf
        self._session_id = session_id
        self._env = env or config.get("env", "<unknown>")

    @property
    def session_id(self):
        return self._session_id

    @property
    def env(self):
        return self._env

    @property
    def exp(self):
        return self._exp

    @exp.setter
    def exp(self, value):
        self._exp = value

    @property
    def iat(self):
        return self._iat

    @iat.setter
    def iat(self, value):
        self._iat = value

    @property
    def nbf(self):
        return self._nbf

    @nbf.setter
    def nbf(self, value):
        self._nbf = value

    def get_log_entry(self):
        d = super(Token, self).get_log_entry()
        d.update(iat=self.iat, exp=self.exp, env=self.env)
        return d

    def encode(self, **extra_payload):
        payload = self.to_dict(**extra_payload)
        return jwt.encode(payload, get_token_secret())

    @classmethod
    def decode(cls, encoded_token, verify=True):
        options = (
            {"verify_signature": False, "verify_exp": True} if not verify else None
        )
        return jwt.decode(
            encoded_token,
            # an unverified decode does not need the key
            get_token_secret() if verify else None,
            algorithms=["HS256"],
            options=options,
        )

    @classmethod
    def from_encoded_token(cls, encoded_token, verify=True):
        decoded = cls.decode(encoded_token, verify=verify)
        try:
            token = Token.from_dict(decoded)
            assert isinstance(token, Token)
        except Exception as e:
            raise errors.unauthorized.InvalidToken(
                "failed parsing token", reason=str(e) or type(e).__name__
            )
        if not token.identity:
            raise errors.unauthorized.InvalidToken("token missing identity")
        return token

    @classmethod
    def create_encoded_token(
        cls, identity, expiration_sec=None, entities=None, **extra_payload
    ):
        if identity.role not in (Role.system,):
            # limit expiration time for all roles but an internal service
            expiration_sec = expiration_sec or cls.default_expiration_sec

        now = datetime.utcnow()
        session_id = uuid4().hex

        token = cls(
            identity=identity, entities=entities, iat=now, session_id=session_id
        )

        if expiration_sec:
            # add 'expiration' claim
            token.exp = now + timedelta(seconds=expiration_sec)

        return token.encode(**extra_payload)

    @classmethod
    def decode_identity(cls, encoded_token):
        # noinspection PyBroadException
        try:
            from ..auth import Identity

            decoded = cls.decode(encoded_token, verify=False)
            return Identity.from_dict(decoded.get("identity", {}))
        except Exception as ex:
            log.error(f"Failed parsing identity from encoded token: {ex}")
