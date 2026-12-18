"""Dashboard forms (design §9; Req 20)."""

from __future__ import annotations

from django import forms

MEET_PREFIX = "https://meet.google.com/"


class JoinForm(forms.Form):
    """Start a bot from the Dashboard. The service does the real validation (Req 20.2)."""

    meeting_url = forms.CharField(label="Meeting URL", max_length=2048,
                                  widget=forms.TextInput(attrs={
                                      "placeholder": f"{MEET_PREFIX}abc-defg-hij",
                                      "autocomplete": "off"}))
    title = forms.CharField(label="Title", max_length=200, required=False)
    name = forms.CharField(label="Bot name", max_length=255, required=False,
                           initial="Meet Bot")
    max_minutes = forms.IntegerField(label="Maximum minutes", min_value=1, max_value=1440,
                                      initial=60)
    can_speak = forms.BooleanField(label="Let the bot speak (Cygnus voice agent)",
                                    required=False)
    translate_to = forms.CharField(label="Translate to", max_length=100, required=False,
                                   help_text="Comma-separated 2-letter codes, e.g. en,hi")
    language_hints = forms.CharField(label="Language hints", max_length=100,
                                     required=False,
                                     help_text="Comma-separated, e.g. hi,en")

    def clean_meeting_url(self) -> str:
        """Req 20.3: only real Google Meet links."""
        url = (self.cleaned_data["meeting_url"] or "").strip()
        if not url.startswith(MEET_PREFIX):
            raise forms.ValidationError(f"The URL must start with {MEET_PREFIX}")
        return url

    def codes(self, field: str) -> tuple[str, ...]:
        raw = self.cleaned_data.get(field) or ""
        return tuple(code.strip().lower() for code in raw.split(",") if code.strip())
