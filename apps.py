from django.apps import AppConfig


class VideoConfig(AppConfig):
    name = "stapel_video"
    label = "video"
    verbose_name = "Video calls"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self):
        # Import-time side effects: comm actions, system checks, error-key
        # registration. Keep each in its own module.
        from . import actions  # noqa: F401
        from . import checks  # noqa: F401
        from . import errors  # noqa: F401
        from . import functions  # noqa: F401

        # GDPR: register the per-app data handler (monolith in-process mode).
        from stapel_core.gdpr import gdpr_registry

        from .gdpr import VideoGDPRProvider

        if not any(p.section == "video" for p in gdpr_registry.providers):
            gdpr_registry.register(VideoGDPRProvider())

        # A host that deletes a user row directly: their live call ends, and a
        # call neither party is left in goes, as in an erasure. Under whatever
        # class the row was loaded, also one defined after this.
        from django.apps import apps
        from django.db.models.signals import class_prepared

        from .calls.parties import watch_user_model

        for model in apps.get_models():
            watch_user_model(model)
        class_prepared.connect(
            watch_user_model, dispatch_uid="stapel_video.watch_user_model"
        )

        # Whether the media server's webhooks arrive, on /api/health/.
        from stapel_core.django.monitoring.health import register_dependency_check

        from .webhook_health import probe

        register_dependency_check("video_webhooks", probe)

        # The erasure protocol (stapel-gdpr 0.5.0+), implemented once in
        # stapel-core: gdpr.erasure.requested -> erase -> gdpr.section.erased
        # with a deterministic receipt inside the erase's transaction, plus
        # the gdpr.owner.probe answer from the same module, plus the
        # deprecated user.deleted. No protocol code is written here.
        #
        # Unconditional, unlike the in-process provider above: until 0.8.0
        # this module was a declared data owner that answered no probe, so a
        # fleet's owners-health said `video: alive=false` and every erasure
        # waited on it forever while the monolith path erased fine. Liveness
        # is answered by the subscriber that erases or it is not evidence of
        # anything.
        from stapel_core.gdpr import register_gdpr_owner

        from .erasure import OWNER, SUBJECT_TYPES, erase_subject

        register_gdpr_owner(OWNER, SUBJECT_TYPES, erase_subject)
