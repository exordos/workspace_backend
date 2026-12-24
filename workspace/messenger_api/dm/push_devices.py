# Copyright 2026 Genesis Corporation.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.

import base64
import enum
import re
import typing

from cryptography.hazmat.primitives.asymmetric import x25519
from restalchemy.common import exceptions as ra_exc
from restalchemy.dm import models, properties, types, types_dynamic
from restalchemy.storage.sql import orm

from workspace.messenger_api.dm import base

HPKE_KIND = "HPKE"
HPKE_ALGORITHM = "HPKE-v1-BASE-X25519-HKDF-SHA256-AES-256-GCM"
X25519_PUBLIC_KEY_BYTES = 32
LEGACY_APNS_APP = "com.exordos.workspace"
IOS_APNS_APP = "com.exordos.workspace.desktop"


class PushDeviceTransport(str, enum.Enum):
    FCM = "fcm"
    APNS = "apns"
    APNS_SANDBOX = "apns_sandbox"


APNS_ENVIRONMENTS = {
    PushDeviceTransport.APNS.value: "production",
    PushDeviceTransport.APNS_SANDBOX.value: "sandbox",
}


class PushDevicePlatform(str, enum.Enum):
    ANDROID = "android"
    IOS = "ios"


def _decode_x25519_public_key(value: str) -> bytes:
    try:
        encoded = value.encode("ascii")
        padding = b"=" * ((4 - len(encoded) % 4) % 4)
        decoded = base64.b64decode(
            encoded + padding,
            altchars=b"-_",
            validate=True,
        )
    except (UnicodeEncodeError, ValueError) as exc:
        raise ra_exc.ValidationErrorException() from exc
    canonical = base64.urlsafe_b64encode(decoded).rstrip(b"=")
    if len(decoded) != X25519_PUBLIC_KEY_BYTES or canonical != encoded:
        raise ra_exc.ValidationErrorException()
    return decoded


class PushDeviceHPKEEncryption(types_dynamic.AbstractKindModel):
    KIND = HPKE_KIND

    algorithm = properties.property(
        types.Enum([HPKE_ALGORITHM]),
        required=True,
    )
    key_uuid = properties.property(types.UUID(), required=True)
    public_key = properties.property(
        types.String(min_length=43, max_length=43),
        required=True,
    )

    def validate(self) -> None:
        _decode_x25519_public_key(self.public_key)


class PushDeviceEncryptionType(types_dynamic.KindModelSelectorType):
    def from_simple_type(self, value: typing.Any) -> typing.Any:
        match value:
            case {"kind": kind, "public_key": str(public_key)} if (
                kind == HPKE_KIND and public_key.endswith("=")
            ):
                value = {**value, "public_key": public_key[:-1]}
        try:
            return super().from_simple_type(value)
        except types_dynamic.UnknownType as exc:
            raise ValueError from exc


PUSH_DEVICE_ENCRYPTION_TYPE = PushDeviceEncryptionType(
    types_dynamic.KindModelType(PushDeviceHPKEEncryption),
)


class PushDevice(
    base.UserScopedModelWithUUID,
    models.ModelWithProject,
    models.ModelWithTimestamp,
    orm.SQLStorableMixin,
):
    __tablename__ = "m_workspace_push_devices"

    app_id = properties.property(
        types.AllowNone(types.Enum([LEGACY_APNS_APP, IOS_APNS_APP])),
        default=None,
    )
    transport = properties.property(
        types.Enum([value.value for value in PushDeviceTransport]),
        required=True,
    )
    platform = properties.property(
        types.Enum([value.value for value in PushDevicePlatform]),
        required=True,
    )
    registration_token = properties.property(
        types.String(min_length=1, max_length=4096),
        required=True,
    )
    encryption = properties.property(
        PUSH_DEVICE_ENCRYPTION_TYPE,
        required=True,
    )

    def validate_registration_key(self) -> None:
        # Validate new writes without making previously stored low-order keys unreadable.
        public_key = x25519.X25519PublicKey.from_public_bytes(
            _decode_x25519_public_key(self.encryption.public_key)
        )
        try:
            x25519.X25519PrivateKey.generate().exchange(public_key)
        except ValueError:
            raise ra_exc.ValidationErrorException() from None

    def validate_registration(self) -> None:
        if self.app_id is not None and self.transport not in APNS_ENVIRONMENTS:
            raise ra_exc.ValidationErrorException()
        if self.transport in APNS_ENVIRONMENTS and (
            self.platform != PushDevicePlatform.IOS.value
            or not re.fullmatch(r"(?:[0-9a-f]{2})+", self.registration_token)
        ):
            raise ra_exc.ValidationErrorException()
        self.validate_registration_key()
