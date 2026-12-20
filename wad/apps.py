from django.apps import AppConfig


class WadConfig(AppConfig):
    name = "wad"

    def ready(self) -> None:
        # Connects the receiver that marks an invitation used when an account is made with it.
        from wad import accounts, addons  # noqa: F401

        addons.check_installed()
