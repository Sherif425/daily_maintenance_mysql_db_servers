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
