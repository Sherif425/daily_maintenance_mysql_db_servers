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


class FirstServerForm(ServerForm):
    """The first server, entered on the same page as a new topology."""

    class Meta(ServerForm.Meta):
        fields = ["name", "host", "port", "username", "password", "ssl_ca"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["password"].required = True
        self.fields["password"].help_text = "Stored encrypted."
