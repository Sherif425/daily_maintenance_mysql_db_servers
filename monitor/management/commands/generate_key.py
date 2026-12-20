from django.core.management.base import BaseCommand

from monitor.crypto import generate_key


class Command(BaseCommand):
    help = "Print a new FIELD_ENCRYPTION_KEY for encrypting stored MySQL passwords."

    def handle(self, *args, **options):
        self.stdout.write(generate_key())
