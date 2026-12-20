"""Add a topology/server from the command line (handy for scripted setup).

The password is read from the MYSQL_PWD-style environment variable named by --password-env
(default MH_SERVER_PASSWORD), so it never appears in shell history or `ps`.
"""

import os

from django.core.management.base import BaseCommand, CommandError

from monitor.models import Server, Topology


class Command(BaseCommand):
    help = "Create or update a server (and its topology)."

    def add_arguments(self, parser):
        parser.add_argument("topology")
        parser.add_argument("name")
        parser.add_argument("host")
        parser.add_argument("--port", type=int, default=3306)
        parser.add_argument("--user", required=True)
        parser.add_argument("--password-env", default="MH_SERVER_PASSWORD")
        parser.add_argument(
            "--kind",
            choices=[k for k, _ in Topology.KIND_CHOICES],
            default=None,
            help="Topology type (only used when the topology is created).",
        )
        parser.add_argument("--ssl-ca", default="")

    def handle(self, *args, **o):
        password = os.environ.get(o["password_env"])
        if password is None:
            raise CommandError(f"Set the {o['password_env']} environment variable to the MySQL password.")
        topo, created = Topology.objects.get_or_create(
            name=o["topology"], defaults={"kind": o["kind"] or Topology.SINGLE}
        )
        server, _ = Server.objects.get_or_create(
            topology=topo, name=o["name"], defaults={"host": o["host"], "port": o["port"], "username": o["user"]}
        )
        server.host, server.port, server.username, server.ssl_ca = o["host"], o["port"], o["user"], o["ssl_ca"]
        server.set_password(password)
        server.save()
        self.stdout.write(
            f"{'Created' if created else 'Updated'} topology {topo.name} ({topo.get_kind_display()}); server {server}"
        )
