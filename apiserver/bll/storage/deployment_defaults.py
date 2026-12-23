"""
The deployment's storage credentials (services.storage_credentials) under a
company's stored storage settings, for the server's own storage access
(deletion).

The storage settings responses report the stored settings only, so a settings
form no longer copies the deployment credentials into the company settings when
it is saved. Without this, a company that saved its own bucket would lose the
deployment credentials for every other bucket.

The rule: the company's top-level defaults are kept when they can authenticate
on their own, otherwise the deployment's whole defaults block is used; the
deployment's entries for buckets the company does not list are added. Every
function here updates the company configuration, built per call, in place and
only reads the deployment one, which is a process-wide cache.
"""

from copy import copy
from typing import Set

from apiserver.bucket_config import (
    S3BucketConfigurations,
    GSBucketConfigurations,
    AzureContainerConfigurations,
)

_AWS_DEFAULTS = (
    "_default_key",
    "_default_secret",
    "_default_token",
    "_default_region",
    "_default_multipart",
    "_default_use_credentials_chain",
    "_default_extra_args",
    "_default_verify",
    "_default_profile",
    "_default_secure",
)

_GS_DEFAULTS = (
    "_default_project",
    "_default_credentials",
    "_default_pool_connections",
    "_default_pool_maxsize",
)


def _copy_defaults(target, source, names) -> None:
    for name in names:
        setattr(target, name, getattr(source, name))


def _aws_defaults_authenticate(config: S3BucketConfigurations) -> bool:
    if config._default_use_credentials_chain:
        return True
    return bool(config._default_key and config._default_secret)


def with_aws_deployment_defaults(
    company: S3BucketConfigurations, deployment: S3BucketConfigurations
) -> S3BucketConfigurations:
    if not (_aws_defaults_authenticate(deployment) or deployment._buckets):
        return company

    if not _aws_defaults_authenticate(company):
        _copy_defaults(company, deployment, _AWS_DEFAULTS)
        # a mutable dict that the deployment config owns
        company._default_extra_args = copy(company._default_extra_args)

    listed = set()
    for bucket in company._buckets:
        listed.add(bucket.get_bucket_host())
    for bucket in deployment._buckets:
        if bucket.get_bucket_host() in listed:
            continue
        added = copy(bucket)
        # the region of the scope the entry came from, not the company's
        if not added.region and not added.host:
            added.region = deployment._default_region
        company._buckets.append(added)

    company._update_prefixes()
    return company


def _gs_prefix_covered(prefix: str, covering: Set[str]) -> bool:
    """
    Whether one of the covering prefixes is this Google bucket prefix or a
    path above it: gs://b covers gs://b/sub1, which does not cover gs://b/sub2
    """
    for other in covering:
        if prefix == other or prefix.startswith(f"{other}/"):
            return True
    return False


def with_gs_deployment_defaults(
    company: GSBucketConfigurations, deployment: GSBucketConfigurations
) -> GSBucketConfigurations:
    if not (deployment._default_credentials or deployment._buckets):
        return company

    if not company._default_credentials:
        _copy_defaults(company, deployment, _GS_DEFAULTS)
    # a Google bucket entry with no credentials of its own still wins its prefix
    # match, so the company's entries take the defaults wherever they are empty
    for bucket in company._buckets:
        company.update_config_with_defaults(bucket)

    # an entry is identified by the prefix it matches, gs://<bucket>/<subdir>:
    # the deployment's entries for other subdirs of a listed bucket are kept, the
    # ones a company entry covers (the same prefix or one under it) are not
    prefix_of = company._get_prefix_from_bucket_config
    listed = set()
    for bucket in company._buckets:
        listed.add(prefix_of(bucket))
    for bucket in deployment._buckets:
        if not _gs_prefix_covered(prefix_of(bucket), listed):
            company._buckets.append(copy(bucket))

    company._update_prefixes()
    return company


def with_azure_deployment_defaults(
    company: AzureContainerConfigurations, deployment: AzureContainerConfigurations
) -> AzureContainerConfigurations:
    listed = set()
    for container in company._container_configs:
        listed.add((container.account_name, container.container_name))
    for container in deployment._container_configs:
        if (container.account_name, container.container_name) not in listed:
            company._container_configs.append(copy(container))
    return company
