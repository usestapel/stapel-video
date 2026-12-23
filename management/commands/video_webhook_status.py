"""``manage.py video_webhook_status`` — do the media server's webhooks arrive?

Prints when the last one was accepted and how many were rejected, and exits
non-zero while they are missing (:func:`stapel_video.webhook_health.silence`).
With ``--wait`` it watches for the next one: start it, join any room, and a
success proves that a webhook reaches this deployment and passes its signature
check.
"""
from time import monotonic, sleep

from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Show when the media server's last webhook was accepted, and fail if they are missing."

    def add_arguments(self, parser):
        parser.add_argument(
            "--wait", type=float, default=0, metavar="SECONDS",
            help="Wait this long for a webhook to be accepted; join a room meanwhile.",
        )

    def handle(self, *args, **options):
        from django.utils import timezone

        from stapel_video import webhook_health

        started, deadline = timezone.now(), monotonic() + options["wait"]
        self._print(webhook_health._row())
        if options["wait"]:
            rejected = False
            while monotonic() < deadline:
                sleep(1)
                row = webhook_health._row()
                if row.last_accepted_at and row.last_accepted_at >= started:
                    self.stdout.write(self.style.SUCCESS("A webhook was accepted."))
                    return
                # Not the end of it: anybody can post to the address.
                rejected = bool(row.last_rejected_at and row.last_rejected_at >= started)
            raise CommandError(
                f"No webhook was accepted within {options['wait']:g} s. " + (
                    "Something was rejected meanwhile: if the media server sent it, "
                    "the API key or secret differs." if rejected else
                    "No rejected one is on record (that can take ten seconds): check "
                    "the address."
                )
            )
        problem = webhook_health.silence()
        if problem is not None:
            raise CommandError(f"{problem.level}: {problem.message}")

    def _print(self, row):
        when = lambda moment: moment.isoformat(timespec="seconds") if moment else "never"  # noqa: E731
        self.stdout.write(f"last accepted: {when(row.last_accepted_at)}")
        self.stdout.write(f"last rejected: {when(row.last_rejected_at)}")
        self.stdout.write(f"rejected: {row.rejected_count} (approximate)")
        self.stdout.write(f"tokens waiting for a webhook since: {when(row.waiting_since)}")
