"""
The storage settings, through the API only. Whether the deployment's own
storage credentials (services.storage_credentials and the AWS_*/GOOGLE_*/AZURE_*
environment) stay out of the responses only shows on a server that has them
configured; the deletion jobs' fallback to them is in apiserver/bll/storage

The tests run on the shared test company: its settings are saved first and put
back as they were
"""

from apiserver.tests.automated import TestService

_PROVIDERS = ("aws", "google", "azure")


class TestStorageSettings(TestService):
    def setUp(self, **kwargs):
        super().setUp(**kwargs)
        saved = self.api.storage.get_settings().settings
        self.defer(self._restore, saved)

    def _restore(self, saved):
        # saved back first, so that a failure leaves the settings set rather than
        # wiped; the providers that were not set are then reset
        stored = {}
        empty = []
        for provider in _PROVIDERS:
            values = saved.get(provider) or {}
            if any(values.values()):
                stored[provider] = values
            else:
                empty.append(provider)
        if stored:
            self.api.storage.set_settings(**stored)
        if empty:
            self.api.storage.reset_settings(keys=empty)

    def _skip_unless_unset(self, *providers):
        settings = self.api.storage.get_settings().settings
        for provider in providers:
            if any((settings.get(provider) or {}).values()):
                self.skipTest(f"the test company has {provider} storage settings")

    def test_unset_providers_return_no_deployment_credentials(self):
        """A provider the company did not set comes back empty"""
        self._skip_unless_unset("google", "azure")
        self.api.storage.set_settings(aws={"key": "AWS_KEY", "secret": "AWS_SECRET"})
        settings = self.api.storage.get_settings().settings
        self.assertEqual(settings.aws.key, "AWS_KEY")
        self.assertFalse(settings.google.credentials_json)
        self.assertFalse(settings.google.buckets)
        self.assertFalse(settings.azure.containers)

    def test_empty_provider_save_clears_it(self):
        """
        A provider saved with no values (a settings form submits every provider)
        is not configured: it comes back empty
        """
        self.api.storage.set_settings(
            aws={"key": "AWS_KEY", "secret": "AWS_SECRET", "region": "us-east-1"}
        )
        self.api.storage.set_settings(
            aws={
                "key": "",
                "secret": "",
                "region": "",
                "token": "",
                "use_credentials_chain": False,
                "buckets": [],
            },
            google={"project": "", "credentials_json": "", "buckets": []},
            azure={"containers": []},
        )
        settings = self.api.storage.get_settings().settings
        self.assertFalse(settings.aws.key)
        self.assertFalse(settings.aws.secret)
        self.assertFalse(settings.aws.use_credentials_chain)
        self.assertFalse(settings.aws.buckets)
        self.assertFalse(settings.google.project)
        self.assertFalse(settings.azure.containers)
