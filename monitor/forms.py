from django import forms

from .models import Server, Topology


class TopologyForm(forms.ModelForm):
    class Meta:
        model = Topology
        fields = ["name", "kind", "description", "enabled", "auto_fix_safe"]
        widgets = {"description": forms.Textarea(attrs={"rows": 2})}


class ServerForm(forms.ModelForm):
    password = forms.CharField(
        widget=forms.PasswordInput(render_value=False),
        required=False,
        help_text="Stored encrypted. Leave blank to keep the current password.",
    )

    class Meta:
        model = Server
        fields = ["topology", "name", "host", "port", "username", "password", "ssl_ca", "enabled"]
        labels = {
            "name": "Server name",
            "host": "Host or IP address",
            "username": "MySQL user",
            "ssl_ca": "TLS CA file (optional)",
        }
        help_texts = {
            "name": "A label for this server in the app, e.g. db01.",
            "host": "Where the app connects to, e.g. 10.0.0.15 or db01.example.com.",
            "port": "MySQL port, usually 3306.",
            "username": "The account the app logs in with. See deploy/monitor_user.sql for the grants it needs.",
        }

    def clean(self):
        data = super().clean()
        if not self.instance.pk and not data.get("password"):
            self.add_error("password", "A password is required for a new server.")
        return data

    def save(self, commit=True):
        server = super().save(commit=False)
        if self.cleaned_data.get("password"):
            server.set_password(self.cleaned_data["password"])
        if commit:
            server.save()
        return server


class LoginForm(forms.Form):
    """MySQL login shared by every server entered on the new-topology page."""

    username = forms.CharField(
        label="MySQL user",
        max_length=80,
        help_text="The account the app logs in with on every server. See deploy/monitor_user.sql for its grants. "
        "For InnoDB Cluster fixes use a cluster admin account.",
    )
    password = forms.CharField(widget=forms.PasswordInput(render_value=False), help_text="Stored encrypted.")
    ssl_ca = forms.CharField(
        label="TLS CA file (optional)",
        max_length=500,
        required=False,
        help_text="Path to a CA file. When set, TLS is required and verified.",
    )


class MemberForm(forms.Form):
    """One server row on the new-topology page. Rows without a host are ignored."""

    host = forms.CharField(
        label="Host or IP address",
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "10.0.0.15 or db01.example.com"}),
    )
    port = forms.IntegerField(label="Port", initial=3306, min_value=1, max_value=65535, required=False)
    name = forms.CharField(
        label="Name (optional)",
        max_length=100,
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "defaults to the host"}),
    )


MAX_MEMBERS = 9
MemberFormSet = forms.formset_factory(MemberForm, extra=MAX_MEMBERS, max_num=MAX_MEMBERS)

# How many server rows to show for each topology type, and the fewest that must be filled in.
MEMBER_ROWS = {Topology.SINGLE: (1, 1), Topology.ASYNC: (2, 2), Topology.GROUP: (3, 1), Topology.INNODB_CLUSTER: (3, 1)}
