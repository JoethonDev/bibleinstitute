from django.contrib.auth.forms import AuthenticationForm, UsernameField
from django.contrib.auth.password_validation import validate_password
from django import forms
from django.forms.models import construct_instance
import secrets

from django.core.exceptions import ValidationError
from django.db.models import Q
from .models import User, Role, Course, AcademicYear, AcademicYearLevel, AttendancePolicy, CourseOffering, Enrollment, Level, QuizType, PromotionRule, HistoricalAcademicSummary, QUIZ_TYPE_CODES, SignupSettings, PublicationStatus, StudentExperienceOverride, StudentExperienceSettings, QuizSettings, assign_academic_date
from .login_lockout import is_account_locked
from .utils.validators import normalize_username, validate_identity_by_type, validate_unique_phone
from .utils.application_uploads import validate_application_file
from django.utils.translation import gettext_lazy as _ # Import gettext_lazy
from django.utils import timezone
from django.conf import settings
from .utils.timezones import user_time_zone_choices
from .utils.countries import country_choices
from .utils.timezones import parse_application_datetime
from .utils.quiz_access import eligible_quiz_students
from .announcements import AnnouncementError, clean_announcement_action
from .payments import academic_payment_scopes_for_student
from .utils.grouped_choices import (
    GroupedByLevelModelChoiceField,
    GroupedByLevelModelMultipleChoiceField,
    level_of_offering,
)


def _joined_date_field(*, required: bool = True, initial=None) -> forms.DateField:
    """Build the joined-date field; ``initial`` may be a date or a callable."""

    return forms.DateField(
        input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
        required=required,
        initial=initial,
    )


# Canonical control classes for the admin workspace. Widgets never carry these
# in templates: one mixin assigns them from the widget type so the admin field
# partial can render every field the same way.
_AW_CONTROL_CLASSES = {
    "select": "aw-select",
    "textarea": "aw-textarea",
    "checkbox": "aw-check-input",
    "file": "aw-input",
    "default": "aw-input",
}

# Legacy Bootstrap control names that must not survive in admin markup.
_AW_RETIRED_CLASSES = frozenset(
    {
        "form-control",
        "form-select",
        "form-check-input",
        "form-control-sm",
        "form-select-sm",
    }
)


def _aw_widget_kind(widget: forms.Widget) -> str:
    if isinstance(widget, (forms.CheckboxInput, forms.CheckboxSelectMultiple)):
        return "checkbox"
    if isinstance(widget, (forms.RadioSelect,)):
        return "checkbox"
    if isinstance(widget, forms.Select):
        return "select"
    if isinstance(widget, forms.Textarea):
        return "textarea"
    if isinstance(widget, forms.FileInput):
        return "file"
    return "default"


def apply_aw_widget_classes(fields: dict) -> None:
    """Assign the admin control class to every rendered widget.

    Existing attributes are preserved (placeholders, ``dir``, ``inputmode``,
    ``min``, ``step``, ``accept``). Retired Bootstrap control classes are
    replaced rather than kept, so the admin shell stops depending on the
    Bootstrap skin rules.
    """

    for field in fields.values():
        widget = field.widget
        if isinstance(widget, forms.HiddenInput):
            continue
        classes = [
            token
            for token in str(widget.attrs.get("class", "")).split()
            if token and token not in _AW_RETIRED_CLASSES
        ]
        control = _AW_CONTROL_CLASSES[_aw_widget_kind(widget)]
        if control not in classes:
            classes.append(control)
        widget.attrs["class"] = " ".join(classes)


class AwFormMixin:
    """Admin form base: one place assigns the workspace control classes."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        apply_aw_widget_classes(self.fields)


class AwForm(AwFormMixin, forms.Form):
    """Form rendered by the admin workspace field partial."""


class AwModelForm(AwFormMixin, forms.ModelForm):
    """Model form rendered by the admin workspace field partial."""


class StudentExperienceOverrideForm(AwForm):
    """Dedicated admin control for one student's presentation mode."""

    student_experience_override = forms.ChoiceField(
        label=_("Student view"),
        choices=StudentExperienceOverride.choices,
    )


def _set_password_if_provided(user: User, password: str | None) -> None:
    if password:
        user.set_password(password)


def apply_cleaned_data_to_locked_instance(form: forms.ModelForm, locked_user: User) -> User:
    """Re-apply validated edits onto a freshly locked row.

    ``is_valid()`` copies ``cleaned_data`` onto ``form.instance`` via
    ``construct_instance()``. Replacing ``form.instance`` with a locked row
    afterwards discards those in-memory edits, so ``save()`` would persist
    the unchanged database values. Call this after any ``cleaned_data``
    overrides and before ``save()`` to carry the edits onto the locked row,
    using the same field/exclude/disabled semantics as model validation.
    """
    exclude = set(getattr(form._meta, "exclude", None) or [])
    exclude |= {
        name for name, field in form.fields.items() if getattr(field, "disabled", False)
    }
    form.instance = locked_user
    construct_instance(form, form.instance, form._meta.fields, exclude or None)
    return locked_user


class CanonicalUsernameField(UsernameField):
    """Render and validate usernames in their canonical lowercase form."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("max_length", 150)
        super().__init__(*args, **kwargs)

    def to_python(self, value):
        return normalize_username(super().to_python(value) or "")

    def bound_data(self, data, initial):
        if isinstance(data, str):
            return normalize_username(data)
        return super().bound_data(data, initial)


class UserLoginForm(AuthenticationForm):
    def __init__(self, *args, **kwargs):
        super(UserLoginForm, self).__init__(*args, **kwargs)
        self.fields['username'].label = _("Username") # Localized
        self.fields['password'].label = _("Password") # Localized

    username = CanonicalUsernameField(widget=forms.TextInput(
        attrs={ 
               'placeholder': _('Username'), # Localized
               'id': 'username'
        }))
    password = forms.CharField(widget=forms.PasswordInput(
        attrs={
            'placeholder': _('Password'), # Localized
            'id': 'password',
        }
    ), strip=False)

    def confirm_login_allowed(self, user):
        super().confirm_login_allowed(user)
        if is_account_locked(user):
            raise ValidationError(
                _("This account is locked after repeated failed logins. Ask an administrator to unlock it."),
                code="account_locked",
            )
    
class UserCreationForm(AwModelForm):
    def __init__(self, *args, **kwargs):
        super(UserCreationForm, self).__init__(*args, **kwargs)
        self.fields['username'].label = _("Username") # Localized
        self.fields['first_name'].label = _("First Name") # Localized
        self.fields['last_name'].label = _("Last Name") # Localized
        self.fields['role'].label = _("Role") # Localized
        self.fields['joined_date'].label = _("Joined Date") # Localized
        self.fields['password'].label = _("Password") # Localized
        self.fields['time_zone'].label = _("Time zone")
        self.fields['time_zone'].choices = user_time_zone_choices()
        self.order_fields(["first_name", "last_name", "username", "password", "joined_date", "role", "time_zone"])

    username = CanonicalUsernameField(widget=forms.TextInput(
        attrs={ 
               'placeholder': _('Username'), # Localized
               'id': 'username'
        }))
    
    first_name = forms.CharField(widget=forms.TextInput(
            attrs={
                'placeholder': _('First Name'), # Localized
                'id': 'first_name',
            }))
    
    last_name = forms.CharField(widget=forms.TextInput(
            attrs={
                'placeholder': _('Last Name'), # Localized
                'id': 'last_name',
            }), required=False)
    
    role = forms.ModelChoiceField(
        queryset=Role.objects.all(),
        widget=forms.Select(),
        required=False
    )

    joined_date = _joined_date_field(required=False, initial=assign_academic_date)

    password = forms.CharField(widget=forms.PasswordInput(
        attrs={
            'placeholder': _('Password'), # Localized
            'id': 'password',
        }), strip=False)

    class Meta:
        model = User
        # Password is a declared input, not a model-bound field. Only save()
        # may replace the stored hash after a non-empty value is submitted.
        fields = ["first_name", "last_name", "username", "joined_date", "role", "time_zone"]
        exclude = []

    def save(self, commit=True):
        user = super(UserCreationForm, self).save(False)
        _set_password_if_provided(user, self.cleaned_data.get("password"))
        if commit:
            user.save()
        return user


class CanonicalUserAdminForm(forms.ModelForm):
    username = CanonicalUsernameField()
    password = forms.CharField(
        required=False,
        strip=False,
        label=_("Password (leave blank to keep current)"),
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )

    class Meta:
        model = User
        fields = "__all__"
        exclude = ["password"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["password"].required = not bool(self.instance.pk)

    def save(self, commit=True):
        user = super().save(commit=False)
        _set_password_if_provided(user, self.cleaned_data.get("password"))
        if commit:
            user.save()
            self.save_m2m()
        return user


def direct_document_field(document_type: str, label, *, required: bool = False):
    """One private application-document picker completed by a direct upload.

    The picker carries the purpose and document type so the shared browser
    uploader can authorize exactly one staging key; the form class then only
    sees the hidden ``direct_upload_token_<field>`` value.
    """

    return forms.FileField(
        required=required,
        label=label,
        widget=forms.FileInput(
            attrs={
                "data-upload-purpose": "application_document",
                "data-upload-document-type": document_type,
                "data-upload-field": document_type,
            }
        ),
    )


class UserUpdateForm(UserCreationForm):
    admin_only_fields = frozenset({
        "role", "time_zone", "application_status", "decision_notes",
        "study_mode", "study_mode_override", "identity_type", "identity_number",
        "enrollment_scope", "is_active",
        "identity_front", "identity_back", "payment", "profile",
        "clear_identity_front", "clear_identity_back", "clear_payment", "clear_profile",
    })

    password = forms.CharField(widget=forms.PasswordInput(
        attrs={
            'placeholder': _('Password'), # Localized
            'id': 'password',
            'autocomplete': 'new-password',
        }), required=False, strip=False)

    joined_date = _joined_date_field()

    email = forms.EmailField(
        max_length=254,
        required=False,
        label=_("Email"),
        widget=forms.EmailInput(attrs={"placeholder": _("Email")}),
    )
    phone = forms.CharField(
        max_length=20,
        required=False,
        label=_("Phone"),
        widget=forms.TextInput(attrs={"placeholder": _("Phone")}),
    )
    country = forms.ChoiceField(
        label=_("Country"),
        choices=country_choices(),
        required=False,
    )
    city = forms.CharField(
        max_length=255,
        required=False,
        label=_("City"),
        widget=forms.TextInput(attrs={"placeholder": _("City")}),
    )
    education_or_job = forms.CharField(
        max_length=255,
        required=False,
        label=_("Educational qualification / occupation"),
        widget=forms.TextInput(attrs={"placeholder": _("Educational qualification / occupation")}),
    )
    priest_name = forms.CharField(
        max_length=255,
        required=False,
        label=_("Confessor Name"),
        widget=forms.TextInput(attrs={"placeholder": _("Confessor Name")}),
    )
    priest_phone = forms.CharField(
        max_length=20,
        required=False,
        label=_("Confessor Phone"),
        widget=forms.TextInput(attrs={"placeholder": _("Confessor Phone")}),
    )
    church = forms.CharField(
        max_length=255,
        required=False,
        label=_("Church"),
        widget=forms.TextInput(attrs={"placeholder": _("Church")}),
    )
    service = forms.CharField(
        max_length=255,
        required=False,
        label=_("Service (if any)"),
        widget=forms.TextInput(attrs={"placeholder": _("Service (if any)")}),
    )
    identity_type = forms.ChoiceField(
        label=_("Identity type"),
        choices=User.IDENTITY_TYPES,
        required=False,
    )
    identity_number = forms.CharField(
        max_length=50,
        required=False,
        label=_("Identity Number"),
        widget=forms.TextInput(attrs={"placeholder": _("Identity Number")}),
    )
    study_mode = forms.ChoiceField(
        label=_("Study mode"),
        choices=User.STUDY_MODES,
        required=False,
    )
    study_mode_override = forms.BooleanField(
        required=False,
        label=_("Study mode override"),
    )
    application_status = forms.ChoiceField(
        label=_("Application status"),
        choices=User.APPLICATION_STATUSES,
        required=False,
    )
    decision_notes = forms.CharField(
        required=False,
        label=_("Decision notes"),
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    enrollment_scope = forms.ModelChoiceField(
        queryset=AcademicYearLevel.objects.none(),
        required=False,
        label=_("Academic year and level"),
    )
    is_active = forms.BooleanField(
        required=False,
        label=_("Active"),
    )
    identity_front = direct_document_field("identity_front", _("Replace identity front"))
    identity_back = direct_document_field("identity_back", _("Replace identity back"))
    payment = direct_document_field("payment", _("Replace payment receipt (optional)"))
    profile = direct_document_field("profile", _("Replace profile photo"))
    clear_identity_front = forms.BooleanField(required=False, label=_("Remove identity front"))
    clear_identity_back = forms.BooleanField(required=False, label=_("Remove identity back"))
    clear_payment = forms.BooleanField(required=False, label=_("Remove payment receipt"))
    clear_profile = forms.BooleanField(required=False, label=_("Remove profile photo"))

    class Meta:
        model = User
        fields = [
            "first_name", "last_name", "username", "joined_date", "role", "time_zone",
            "email", "phone", "country", "city", "education_or_job", "priest_name", "priest_phone",
            "church", "service", "identity_type", "identity_number", "study_mode",
            "study_mode_override", "is_active", "application_status", "decision_notes", "enrollment_scope",
            "identity_front", "identity_back", "payment", "profile",
            "clear_identity_front", "clear_identity_back", "clear_payment", "clear_profile",
        ]
        exclude = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["password"].label = _("Password (leave blank to keep current)")
        self.fields["first_name"].required = False
        current_country = getattr(self.instance, "country", None)
        if current_country and current_country not in dict(country_choices()):
            self.fields["country"].choices = [(current_country, current_country)] + list(self.fields["country"].choices)
        self.fields["enrollment_scope"].queryset = AcademicYearLevel.objects.filter(
            academic_year__is_active=True,
        ).select_related("academic_year", "level").order_by(
            "level__ordering", "academic_year__ordering",
        )
        active_enrollment = Enrollment.objects.filter(
            student=self.instance,
            academic_year_level__academic_year__is_active=True,
            enrollment_type=Enrollment.Type.NORMAL,
            course_offering__isnull=True,
            status=Enrollment.Status.ACTIVE,
        ).select_related("academic_year_level").first()
        if active_enrollment:
            self.fields["enrollment_scope"].initial = active_enrollment.academic_year_level_id

    def clean_phone(self):
        phone = self.cleaned_data.get("phone")
        if not phone:
            return None
        return validate_unique_phone(phone, exclude_user_id=self.instance.pk)

    def clean_identity_number(self):
        identity_number = self.cleaned_data.get("identity_number")
        identity_type = self.cleaned_data.get("identity_type")
        if not identity_number:
            return None
        if identity_type and identity_number:
            try:
                validate_identity_by_type(identity_type, identity_number)
            except ValidationError as exc:
                raise forms.ValidationError(exc.message if hasattr(exc, "message") else str(exc))
        return identity_number

class LessonEditorForm(AwForm):
    lesson_name = forms.CharField(max_length=255, label=_("Lesson Name"))
    description = forms.CharField(required=False, label=_("Lesson Description"))
    course_offering = forms.ModelChoiceField(queryset=CourseOffering.objects.none(), label=_("Course Offering"))
    opening_date = forms.CharField(
        required=False,
        label=_("Available from"),
        widget=forms.DateTimeInput(attrs={"type": "datetime-local", "class": "form-control"}),
    )
    status = forms.ChoiceField(choices=PublicationStatus.choices, label=_("Status"))

    def __init__(self, *args, current_offering_id=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["course_offering"].queryset = CourseOffering.objects.filter(
            Q(academic_year_level__academic_year__is_active=True) | Q(pk=current_offering_id)
        ).select_related(
            "course", "academic_year_level__level", "academic_year_level__academic_year"
        ).order_by("academic_year_level__level__ordering", "course__name", "academic_year_level__academic_year__ordering", "pk")

    def clean_opening_date(self):
        value = self.cleaned_data["opening_date"]
        if not value:
            return None
        try:
            return parse_application_datetime(value)
        except (TypeError, ValueError):
            raise forms.ValidationError(_("Enter a valid date and time."))


class CourseForm(AwModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['name'].label = _("Course Name")
        self.fields['description'].label = _("Course Description")
        self.fields['description'].required = False
        self.fields['instructor'].label = _("Instructor")
        self.fields['instructor'].required = False
        self.fields['level'].label = _("Level")
        self.fields['level'].queryset = Level.objects.order_by("ordering")

    class Meta:
        model = Course
        fields = "__all__"

class AcademicYearForm(AwModelForm):
    def __init__(self, *args, **kwargs):
        level_choices = kwargs.pop("level_choices", None)
        super().__init__(*args, **kwargs)
        levels = list(level_choices) if level_choices is not None else list(Level.objects.order_by("ordering"))
        level_ids = [level.pk for level in levels]
        level_queryset = Level.objects.filter(pk__in=level_ids).order_by("ordering")
        self.fields["name"].label = _("Academic year name")
        self.fields["levels"].label = _("Levels")
        self.fields["starts_on"].label = _("Start date")
        self.fields["ends_on"].label = _("End date")
        self.fields["ordering"].label = _("Ordering")
        self.fields["graduation_level"].label = _("Graduation level")
        self.fields["graduation_level"].help_text = _("The level whose completion opens the graduation gallery for this year.")
        self.fields["levels"].queryset = level_queryset
        self.fields["levels"].required = True
        self.fields["levels"].choices = [(level.pk, level.display_name) for level in levels]
        self.fields["graduation_level"].queryset = level_queryset
        self.fields["graduation_level"].required = False
        self.fields["graduation_level"].choices = [
            ("", "---------"),
            *((level.pk, level.display_name) for level in levels),
        ]

    class Meta:
        model = AcademicYear
        fields = ["name", "levels", "starts_on", "ends_on", "ordering", "graduation_level"]
        widgets = {
            "name": forms.TextInput(attrs={"class": "form-control", "required": True}),
            "levels": forms.SelectMultiple(attrs={"class": "form-select", "required": True, "size": 5}),
            "starts_on": forms.DateInput(attrs={"type": "date", "class": "form-control"}),
            "ends_on": forms.DateInput(attrs={"type": "date", "class": "form-control"}),
            "ordering": forms.NumberInput(attrs={"class": "form-control", "min": 1}),
            "graduation_level": forms.Select(attrs={"class": "form-select"}),
        }

    def clean(self):
        cleaned = super().clean()
        starts_on = cleaned.get("starts_on")
        ends_on = cleaned.get("ends_on")
        if starts_on and ends_on and starts_on >= ends_on:
            raise forms.ValidationError(_("End date must be after start date."))
        graduation_level = cleaned.get("graduation_level")
        levels = cleaned.get("levels")
        if graduation_level is not None and levels is not None and graduation_level not in levels:
            raise forms.ValidationError(_("The graduation level must be one of the opened levels."))
        return cleaned


class CourseOfferingForm(AwModelForm):
    class Meta:
        model = CourseOffering
        fields = ["course", "academic_year_level", "instructor", "status"]
        widgets = {
            "course": forms.Select(attrs={"class": "form-select"}),
            "academic_year_level": forms.Select(attrs={"class": "form-select"}),
            "instructor": forms.TextInput(attrs={"class": "form-control"}),
            "status": forms.Select(attrs={"class": "form-select"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["course"].label = _("Course")
        self.fields["academic_year_level"].label = _("Academic year and level")
        self.fields["instructor"].label = _("Instructor")
        self.fields["status"].label = _("Status")
        if "academic_year_level" in self.data:
            try:
                scope_id = int(self.data.get("academic_year_level"))
                scope = AcademicYearLevel.objects.select_related("level").get(pk=scope_id)
                self.fields["course"].queryset = Course.objects.filter(level=scope.level)
            except (ValueError, TypeError, AcademicYearLevel.DoesNotExist):
                pass
        elif self.instance and self.instance.pk and self.instance.academic_year_level_id:
                self.fields["course"].queryset = Course.objects.filter(level=self.instance.academic_year_level.level)


class AcademicYearLevelWeekdayForm(AwModelForm):
    meeting_weekdays = forms.MultipleChoiceField(
        choices=[
            (0, _("Monday")),
            (1, _("Tuesday")),
            (2, _("Wednesday")),
            (3, _("Thursday")),
            (4, _("Friday")),
            (5, _("Saturday")),
            (6, _("Sunday")),
        ],
        label=_("Meeting weekdays"),
        widget=forms.SelectMultiple(attrs={"class": "form-select", "size": 7}),
        required=False,
    )

    class Meta:
        model = AcademicYearLevel
        fields = ["meeting_weekdays"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial["meeting_weekdays"] = [str(day) for day in (self.instance.meeting_weekdays or [])]

    def clean_meeting_weekdays(self):
        return sorted({int(day) for day in self.cleaned_data["meeting_weekdays"]})


class AttendancePolicyForm(AwModelForm):
    class Meta:
        model = AttendancePolicy
        fields = [
            "entrance_deadline", "exit_time", "buffer_minutes",
            "online_full_days", "online_partial_days", "online_partial_value",
        ]
        labels = {
            "entrance_deadline": _("Entrance deadline"),
            "exit_time": _("Meeting exit time"),
            "buffer_minutes": _("Buffer (minutes)"),
            "online_full_days": _("Full score within days"),
            "online_partial_days": _("Partial score within days"),
            "online_partial_value": _("Partial score value"),
        }
        widgets = {
            "entrance_deadline": forms.TimeInput(
                attrs={"type": "time", "class": "form-control"}, format="%H:%M"
            ),
            "exit_time": forms.TimeInput(
                attrs={"type": "time", "class": "form-control"}, format="%H:%M"
            ),
            "buffer_minutes": forms.NumberInput(
                attrs={"class": "form-control", "min": 0, "max": 120}
            ),
            "online_full_days": forms.NumberInput(
                attrs={"class": "form-control", "min": 1}
            ),
            "online_partial_days": forms.NumberInput(
                attrs={"class": "form-control", "min": 1}
            ),
            "online_partial_value": forms.NumberInput(
                attrs={"class": "form-control", "min": 0, "max": 1, "step": "0.01"}
            ),
        }

    def clean_buffer_minutes(self):
        minutes = self.cleaned_data["buffer_minutes"]
        if minutes > 120:
            raise ValidationError(_("The buffer cannot exceed 120 minutes."))
        return minutes

class HistoricalIntakeForm(AwForm):
    source_year_level = forms.ModelChoiceField(
        queryset=AcademicYearLevel.objects.none(),
        widget=forms.Select(attrs={"class": "form-select"}),
        label=_("Historical academic scope"),
    )
    source_name = forms.CharField(widget=forms.TextInput(attrs={"class": "form-control"}), label=_("Source student name"))
    account_action = forms.ChoiceField(
        choices=(("find", _("Find existing account")), ("create", _("Create new account"))),
        widget=forms.Select(attrs={"class": "form-select"}),
        label=_("Account action"),
    )
    lms_user_id = forms.IntegerField(required=False, min_value=1, label=_("LMS user ID"), widget=forms.NumberInput(attrs={"class": "form-control"}))
    lms_username = CanonicalUsernameField(required=False, label=_("LMS username"), widget=forms.TextInput(attrs={"class": "form-control"}))
    lms_email = forms.EmailField(required=False, label=_("LMS email"), widget=forms.EmailInput(attrs={"class": "form-control"}))
    username = CanonicalUsernameField(required=False, widget=forms.TextInput(attrs={"class": "form-control"}), label=_("New username"))
    first_name = forms.CharField(required=False, label=_("First name"), widget=forms.TextInput(attrs={"class": "form-control"}))
    last_name = forms.CharField(required=False, label=_("Last name"), widget=forms.TextInput(attrs={"class": "form-control"}))
    historical_outcome = forms.ChoiceField(
        choices=HistoricalAcademicSummary.Outcome.choices,
        initial=HistoricalAcademicSummary.Outcome.PENDING_REVIEW,
        widget=forms.Select(attrs={"class": "form-select"}),
        label=_("Historical outcome"),
    )
    destination_scope = forms.ModelChoiceField(
        queryset=AcademicYearLevel.objects.none(),
        required=False,
        widget=forms.Select(attrs={"class": "form-select"}),
        label=_("Destination academic scope"),
    )
    promote_now = forms.BooleanField(required=False, label=_("Promote after review"))
    exceptional_offering_ids = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "12, 15"}),
        label=_("Failed course offering IDs"),
    )
    notes = forms.CharField(required=False, label=_("Notes"), widget=forms.Textarea(attrs={"class": "form-control", "rows": 3}))
    promotion_reason = forms.CharField(required=False, widget=forms.Textarea(attrs={"class": "form-control", "rows": 2}), label=_("Promotion reason"))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["source_year_level"].queryset = AcademicYearLevel.objects.filter(academic_year__is_active=False).select_related("academic_year", "level").order_by("academic_year__ordering", "level__ordering")
        self.fields["destination_scope"].queryset = AcademicYearLevel.objects.filter(academic_year__is_active=True).select_related("academic_year", "level").order_by("level__ordering")

    def clean(self):
        cleaned = super().clean()
        action = cleaned.get("account_action")
        if action == "find" and not any(cleaned.get(field) for field in ("lms_user_id", "lms_username", "lms_email")):
            self.add_error("lms_username", _("Find mode requires an LMS user ID, username, or email."))
        if action == "create" and not cleaned.get("username"):
            self.add_error("username", _("Create mode requires a new username."))
        if cleaned.get("promote_now") and cleaned.get("historical_outcome") == HistoricalAcademicSummary.Outcome.PENDING_REVIEW:
            self.add_error("historical_outcome", _("Review the historical outcome before promotion."))
        if cleaned.get("promote_now") and not cleaned.get("promotion_reason", "").strip():
            self.add_error("promotion_reason", _("A manual historical promotion requires a reason."))
        return cleaned


class ExceptionalCourseAssignmentForm(AwForm):
    student_identifier = forms.CharField(
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": _("Username or numeric student ID")}),
        label=_("Student"),
    )
    course_offerings = forms.ModelMultipleChoiceField(
        queryset=CourseOffering.objects.none(),
        widget=forms.CheckboxSelectMultiple,
        label=_("Failed course offerings"),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["course_offerings"].queryset = CourseOffering.objects.filter(
            academic_year_level__academic_year__is_active=True,
            status="published",
        ).select_related("course", "academic_year_level__level").order_by("academic_year_level__level__ordering", "course__name")

    def clean_student_identifier(self):
        value = self.cleaned_data["student_identifier"].strip()
        queryset = User.objects.select_related("role")
        if value.isdigit():
            student = queryset.filter(pk=int(value)).first()
        else:
            student = queryset.filter(username=normalize_username(value)).first()
        if student is None or not student.role or student.role.role != "student":
            raise forms.ValidationError(_("Select an existing student account."))
        return student


class HistoricalExistingBulkForm(AwForm):
    """Find-mode bulk intake for existing students (1-50 per run)."""

    students = forms.ModelMultipleChoiceField(
        queryset=User.objects.none(),
        # Rendered manually as tick/untick checkboxes in the intake template;
        # validation still runs against this queryset, bounded to submitted IDs.
        widget=forms.CheckboxSelectMultiple(attrs={"class": "form-check-input"}),
        label=_("Existing students"),
    )
    student_search = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={
            "class": "form-control",
            "placeholder": _("Search username, email, or name"),
            "hx-get": "",
            "hx-target": "#existing-student-picker",
            "hx-select": "#existing-student-picker",
            "hx-swap": "outerHTML",
            "hx-include": "#existing-student-picker",
            "hx-trigger": "keyup changed delay:400ms, search",
        }),
        label=_("Search students"),
    )
    source_year_level = forms.ModelChoiceField(
        queryset=AcademicYearLevel.objects.none(),
        widget=forms.Select(attrs={"class": "form-select"}),
        label=_("Historical academic scope"),
    )
    historical_outcome = forms.ChoiceField(
        choices=HistoricalAcademicSummary.Outcome.choices,
        initial=HistoricalAcademicSummary.Outcome.PENDING_REVIEW,
        widget=forms.Select(attrs={"class": "form-select"}),
        label=_("Historical outcome"),
    )
    destination_scope = forms.ModelChoiceField(
        queryset=AcademicYearLevel.objects.none(),
        required=False,
        widget=forms.Select(attrs={"class": "form-select"}),
        label=_("Destination academic scope"),
    )
    promote_now = forms.BooleanField(required=False, label=_("Promote after review"))
    exceptional_offering_ids = forms.CharField(
        required=False,
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "12, 15"}),
        label=_("Failed course offering IDs"),
    )
    notes = forms.CharField(required=False, label=_("Notes"), widget=forms.Textarea(attrs={"class": "form-control", "rows": 2}))
    promotion_reason = forms.CharField(required=False, widget=forms.Textarea(attrs={"class": "form-control", "rows": 2}), label=_("Promotion reason"))

    def __init__(self, *args, student_options=None, **kwargs):
        # The single-intake form is rendered on the same page and owns the
        # unprefixed field ids; prefix this form's DOM ids so the two forms
        # never emit duplicate id attributes. POST field names are unchanged.
        kwargs.setdefault("auto_id", "id_existing_%s")
        super().__init__(*args, **kwargs)
        self.fields["source_year_level"].queryset = AcademicYearLevel.objects.filter(academic_year__is_active=False).select_related("academic_year", "level").order_by("academic_year__ordering", "level__ordering")
        self.fields["destination_scope"].queryset = AcademicYearLevel.objects.filter(academic_year__is_active=True).select_related("academic_year", "level").order_by("level__ordering")
        if student_options is not None:
            self.fields["students"].queryset = student_options

    def clean_students(self):
        students = list(self.cleaned_data["students"])
        if not students or len(students) > 50:
            raise forms.ValidationError(_("Select between one and 50 students."))
        return students

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("promote_now") and cleaned.get("historical_outcome") == HistoricalAcademicSummary.Outcome.PENDING_REVIEW:
            self.add_error("historical_outcome", _("Review the historical outcome before promotion."))
        if cleaned.get("promote_now") and not cleaned.get("promotion_reason", "").strip():
            self.add_error("promotion_reason", _("A manual historical promotion requires a reason."))
        return cleaned


class OfferingCopyForm(AwForm):
    source_year_level = forms.ModelChoiceField(queryset=AcademicYearLevel.objects.none(), label=_("Source academic scope"))
    target_year_level = forms.ModelChoiceField(queryset=AcademicYearLevel.objects.none(), label=_("Target academic scope"))
    offerings = GroupedByLevelModelMultipleChoiceField(
        queryset=CourseOffering.objects.none(),
        level_of=level_of_offering,
        widget=forms.SelectMultiple(attrs={"class": "form-select", "size": 8}),
        required=True,
        label=_("Offerings to copy"),
    )
    copy_lessons = forms.BooleanField(required=False, initial=True, label=_("Copy lessons"))
    copy_quizzes = forms.BooleanField(required=False, initial=True, label=_("Copy quizzes"))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["source_year_level"].label = _("Source Academic Scope")
        self.fields["target_year_level"].label = _("Target Academic Scope")
        source_scopes = AcademicYearLevel.objects.filter(
            academic_year__is_active=False,
        ).select_related("academic_year", "level").order_by(
            "academic_year__ordering", "level__ordering"
        )
        target_scopes = AcademicYearLevel.objects.filter(
            academic_year__is_active=True,
        ).select_related("academic_year", "level").order_by(
            "academic_year__ordering", "level__ordering"
        )
        self.fields["source_year_level"].queryset = source_scopes
        self.fields["target_year_level"].queryset = target_scopes
        source_id = self.data.get("source_year_level") if self.is_bound else None
        if source_id:
            try:
                self.fields["offerings"].queryset = CourseOffering.objects.filter(
                    academic_year_level_id=int(source_id)
                ).select_related(
                    "course", "academic_year_level__level"
                ).order_by("academic_year_level__level__ordering", "course__name", "pk")
            except (TypeError, ValueError):
                pass

    def clean(self):
        cleaned = super().clean()
        source = cleaned.get("source_year_level")
        target = cleaned.get("target_year_level")
        if source and target and source.pk == target.pk:
            raise forms.ValidationError(_("Source and target academic scopes must be different."))
        if source and source.academic_year.is_active:
            self.add_error("source_year_level", _("The source scope must belong to an inactive academic year."))
        if target and not target.academic_year.is_active:
            self.add_error("target_year_level", _("The target scope must belong to the active academic year."))
        if source and target and source.level_id != target.level_id:
            raise forms.ValidationError(_("Source and target levels must match."))
        if not cleaned.get("copy_lessons") and not cleaned.get("copy_quizzes"):
            raise forms.ValidationError(_("Select lessons, quizzes, or both to copy."))
        return cleaned




class PromotionFormulaForm(AwForm):
    academic_year_level = forms.ModelChoiceField(
        queryset=AcademicYearLevel.objects.filter(academic_year__is_active=True).select_related("academic_year", "level").order_by(
            "academic_year__ordering", "level__ordering"
        ),
        widget=forms.Select(attrs={"class": "form-select"}),
        label=_("Academic year and level"),
    )
    course_offering = GroupedByLevelModelChoiceField(
        queryset=CourseOffering.objects.filter(academic_year_level__academic_year__is_active=True)
        .select_related("course", "academic_year_level__level")
        .order_by("academic_year_level__level__ordering", "course__name", "pk"),
        level_of=level_of_offering,
        required=False,
        empty_label=_("All courses"),
        widget=forms.Select(attrs={"class": "form-select"}),
        label=_("Course offering"),
    )
    overall_pass_percent = forms.DecimalField(
        min_value=0, max_value=100, max_digits=5, decimal_places=2,
        label=_("Overall passing percentage"),
        widget=forms.NumberInput(attrs={"class": "form-control", "min": 0, "max": 100, "step": "0.01"}),
    )
    evaluation_starts_on = forms.DateField(
        label=_("Evaluation start date"),
        widget=forms.DateInput(attrs={"type": "date", "class": "form-control"}),
    )
    evaluation_ends_on = forms.DateField(
        label=_("Evaluation end date"),
        widget=forms.DateInput(attrs={"type": "date", "class": "form-control"}),
    )
    failed_courses_repeat_threshold = forms.IntegerField(
        min_value=1,
        label=_("Failed-course repeat threshold"),
        widget=forms.NumberInput(attrs={"class": "form-control", "min": 1, "step": 1}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        scope_id = self.data.get("academic_year_level") or self.initial.get("academic_year_level")
        if scope_id:
            self.fields["course_offering"].queryset = self.fields["course_offering"].queryset.filter(
                academic_year_level_id=scope_id
            )
        self.fields["course_offering"].label_from_instance = lambda offering: offering.course.name

    def clean(self):
        cleaned = super().clean()
        scope = cleaned.get("academic_year_level")
        offering = cleaned.get("course_offering")
        starts_on = cleaned.get("evaluation_starts_on")
        ends_on = cleaned.get("evaluation_ends_on")
        today = timezone.localdate()
        if scope and offering and offering.academic_year_level_id != scope.pk:
            self.add_error("course_offering", _("Course offering must belong to the selected academic scope."))
        if scope and starts_on and ends_on:
            year = scope.academic_year
            if starts_on > ends_on:
                self.add_error("evaluation_ends_on", _("Evaluation end date must not be before the start date."))
            if not year.starts_on <= starts_on <= year.ends_on:
                self.add_error("evaluation_starts_on", _("Evaluation start date must be inside the academic year."))
            if not year.starts_on <= ends_on <= year.ends_on:
                self.add_error("evaluation_ends_on", _("Evaluation end date must be inside the academic year."))
            if ends_on > min(today, year.ends_on):
                self.add_error("evaluation_ends_on", _("Evaluation end date cannot be in the future."))
        return cleaned


class PromotionRuleForm(AwForm):
    metric = forms.ChoiceField(
        choices=PromotionRule.Metric.choices,
        label=_("Metric"),
        widget=forms.Select(attrs={"class": "form-select rule-metric"}),
    )
    quiz_type = forms.ModelChoiceField(
        queryset=QuizType.objects.filter(code__in=QUIZ_TYPE_CODES).order_by("code"),
        required=False,
        empty_label=_("All quiz types"),
        label=_("Quiz type"),
        widget=forms.Select(attrs={"class": "form-select rule-quiz-type"}),
    )
    weight_percent = forms.DecimalField(
        required=False, min_value=0, max_value=100, max_digits=5, decimal_places=2,
        label=_("Weight percentage"),
        widget=forms.NumberInput(attrs={"class": "form-control", "min": 0, "max": 100, "step": "0.01"}),
    )
    minimum_percent = forms.DecimalField(
        required=False, min_value=0, max_value=100, max_digits=5, decimal_places=2,
        label=_("Minimum percentage"),
        widget=forms.NumberInput(attrs={"class": "form-control", "min": 0, "max": 100, "step": "0.01"}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["quiz_type"].label_from_instance = lambda quiz_type: (
            f"{quiz_type.name_en} - {quiz_type.name_ar}" if quiz_type.name_ar else quiz_type.name_en
        )

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("metric") == PromotionRule.Metric.ATTENDANCE and cleaned.get("quiz_type"):
            self.add_error("quiz_type", _("Attendance rules cannot select a quiz type."))
        return cleaned

class CSVUploadForm(AwForm):
    """Legacy user CSV upload; the file may arrive as a direct-upload capability."""

    csv_file = forms.FileField(
        label=_("CSV File"),
        help_text=_("Upload a .csv file with user data."),
        required=False,
        widget=forms.FileInput(
            attrs={
                "data-upload-purpose": "legacy_user_csv",
                "data-upload-field": "csv_file",
            }
        ),
    )

    def clean(self):
        cleaned_data = super().clean()
        if not cleaned_data.get("csv_file") and not (
            self.data.get("direct_upload_token_csv_file") or ""
        ).strip():
            self.add_error("csv_file", _("This field is required."))
        return cleaned_data


class QuizExceptionalOpeningForm(AwForm):
    students = forms.ModelMultipleChoiceField(
        queryset=User.objects.none(),
        label=_("Students"),
        widget=forms.SelectMultiple(attrs={
            "class": "form-select",
            "size": 8,
            "data-exceptional-student-options": "true",
        }),
    )
    opening_date = forms.CharField(
        label=_("Exceptional opening date"),
        widget=forms.DateTimeInput(attrs={"type": "datetime-local", "class": "form-control"}),
    )
    closing_date = forms.CharField(
        label=_("Exceptional closing date"),
        widget=forms.DateTimeInput(attrs={"type": "datetime-local", "class": "form-control"}),
    )

    def __init__(self, *args, quiz, **kwargs):
        self.quiz = quiz
        super().__init__(*args, **kwargs)
        self.fields["students"].queryset = eligible_quiz_students(quiz)
        self.fields["students"].label_from_instance = self._student_label

    @staticmethod
    def _student_label(student):
        full_name = student.get_full_name().strip()
        return f"{student.username} - {full_name}" if full_name else student.username

    def _parse_datetime(self, value):
        try:
            return parse_application_datetime(value)
        except (TypeError, ValueError):
            raise forms.ValidationError(_("Enter a valid date and time."))

    def clean_opening_date(self):
        return self._parse_datetime(self.cleaned_data["opening_date"])

    def clean_closing_date(self):
        return self._parse_datetime(self.cleaned_data["closing_date"])

    def clean(self):
        cleaned = super().clean()
        opening_date = cleaned.get("opening_date")
        closing_date = cleaned.get("closing_date")
        if opening_date and closing_date and closing_date <= opening_date:
            self.add_error("closing_date", _("Closing date must be after opening date."))
        return cleaned


class ApplicationAdminForm(AwModelForm):
    username = CanonicalUsernameField(
        widget=forms.TextInput(attrs={"placeholder": _("Username")})
    )
    password = forms.CharField(
        required=False,
        strip=False,
        label=_("Password (leave blank to keep current)"),
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )
    joined_date = _joined_date_field()
    time_zone = forms.ChoiceField(label=_("Time zone"), choices=(), required=True)
    identity_front = direct_document_field("identity_front", _("Replace identity front"))
    identity_back = direct_document_field("identity_back", _("Replace identity back"))
    payment = direct_document_field("payment", _("Replace payment receipt (optional)"))
    profile = direct_document_field("profile", _("Replace profile photo"))
    clear_identity_front = forms.BooleanField(required=False, label=_("Remove identity front"))
    clear_identity_back = forms.BooleanField(required=False, label=_("Remove identity back"))
    clear_payment = forms.BooleanField(required=False, label=_("Remove payment receipt"))
    clear_profile = forms.BooleanField(required=False, label=_("Remove profile photo"))
    country = forms.ChoiceField(label=_("Country"), choices=country_choices(), required=False)
    enrollment_scope = forms.ModelChoiceField(
        queryset=AcademicYearLevel.objects.none(),
        required=False,
        label=_("Academic year and level"),
    )

    class Meta:
        model = User
        fields = [
            "first_name", "last_name", "username", "email", "joined_date", "phone", "country", "city",
            "education_or_job", "priest_name", "priest_phone", "church", "service", "identity_type",
            "identity_number", "time_zone", "study_mode", "study_mode_override", "role", "is_active",
            "application_status", "decision_notes", "enrollment_scope",
            "identity_front", "identity_back", "payment", "profile",
            "clear_identity_front", "clear_identity_back", "clear_payment", "clear_profile",
        ]
        widgets = {
            "first_name": forms.TextInput(attrs={"placeholder": _("First Name")}),
            "last_name": forms.TextInput(attrs={"placeholder": _("Last Name")}),
            "email": forms.EmailInput(attrs={"placeholder": _("Email")}),
            "phone": forms.TextInput(attrs={"placeholder": _("Phone")}),
            "city": forms.TextInput(attrs={"placeholder": _("City")}),
            "education_or_job": forms.TextInput(attrs={"placeholder": _("Educational qualification / occupation")}),
            "priest_name": forms.TextInput(attrs={"placeholder": _("Confessor Name")}),
            "priest_phone": forms.TextInput(attrs={"placeholder": _("Confessor Phone")}),
            "church": forms.TextInput(attrs={"placeholder": _("Church")}),
            "service": forms.TextInput(attrs={"placeholder": _("Service (if any)")}),
            "identity_number": forms.TextInput(attrs={"placeholder": _("Identity Number")}),
            "decision_notes": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        labels = {
            "username": _("Username"),
            "password": _("Password"),
            "time_zone": _("Time zone"),
            "first_name": _("First name"),
            "last_name": _("Last name"),
            "joined_date": _("Joined date"),
            "role": _("Role"),
            "is_active": _("Active"),
            "application_status": _("Application status"),
            "decision_notes": _("Decision notes"),
            "email": _("Email"),
            "phone": _("Phone"),
            "country": _("Country"),
            "city": _("City"),
            "education_or_job": _("Educational qualification / occupation"),
            "priest_name": _("Confessor Name"),
            "priest_phone": _("Confessor Phone"),
            "church": _("Church"),
            "service": _("Service (if any)"),
            "identity_type": _("Identity type"),
            "identity_number": _("Identity Number"),
            "study_mode": _("Study mode"),
            "study_mode_override": _("Study mode override"),
        }
        for field_name, label in labels.items():
            if field_name in self.fields:
                self.fields[field_name].label = label
        self.order_fields([
            "first_name", "last_name", "username", "email", "password", "joined_date",
            "phone", "country", "city", "education_or_job", "priest_name",
            "priest_phone", "church", "service", "identity_type", "identity_number",
            "time_zone", "study_mode", "study_mode_override", "role", "is_active",
            "application_status", "decision_notes", "enrollment_scope",
            "identity_front", "identity_back",
            "payment", "profile", "clear_identity_front", "clear_identity_back",
            "clear_payment", "clear_profile",
        ])
        self.fields["time_zone"].choices = user_time_zone_choices()
        self.fields["time_zone"].initial = getattr(self.instance, "time_zone", None) or settings.TIME_ZONE
        self.fields["enrollment_scope"].queryset = AcademicYearLevel.objects.filter(
            academic_year__is_active=True,
        ).select_related("academic_year", "level").order_by(
            "level__ordering", "academic_year__ordering",
        )
        if getattr(self.instance, "pk", None):
            active_enrollment = Enrollment.objects.filter(
                student=self.instance,
                academic_year_level__academic_year__is_active=True,
                enrollment_type=Enrollment.Type.NORMAL,
                course_offering__isnull=True,
                status=Enrollment.Status.ACTIVE,
            ).select_related("academic_year_level").first()
            if active_enrollment:
                self.fields["enrollment_scope"].initial = active_enrollment.academic_year_level_id
        current_country = getattr(self.instance, "country", None)
        if current_country and current_country not in dict(country_choices()):
            self.fields["country"].choices = [(current_country, current_country)] + list(self.fields["country"].choices)
        self.fields["country"].widget.attrs.update({
            "id": "id_country",
            "data-country-select": "true",
            "data-search-placeholder": _("Search countries"),
            "aria-label": _("Search countries"),
        })

    def clean_phone(self):
        phone = self.cleaned_data.get("phone")
        if not phone:
            return None
        return validate_unique_phone(phone, exclude_user_id=self.instance.pk)

    def clean_identity_number(self):
        identity_number = self.cleaned_data.get("identity_number")
        identity_type = self.cleaned_data.get("identity_type")
        if identity_type and identity_number:
            try:
                validate_identity_by_type(identity_type, identity_number)
            except ValidationError as exc:
                raise forms.ValidationError(exc.message if hasattr(exc, "message") else str(exc))
        return identity_number or None

    def clean(self):
        cleaned = super().clean()
        scope = cleaned.get("enrollment_scope")
        if scope and not scope.academic_year.is_active:
            self.add_error("enrollment_scope", _("Select a scope in the active academic year."))
        return cleaned

    def save(self, commit=True):
        user = super().save(commit=False)
        _set_password_if_provided(user, self.cleaned_data.get("password"))
        if commit:
            user.save()
        return user


class SignupForm(forms.ModelForm):
    username = CanonicalUsernameField(
        max_length=150,
        widget=forms.TextInput(attrs={"placeholder": _("Username"), "id": "username"}),
    )
    password = forms.CharField(
        widget=forms.PasswordInput(attrs={'placeholder': _('Password'), 'id': 'password'}),
        strip=False,
    )
    full_name = forms.CharField(
        label=_("Full Name"),
        max_length=255,
        widget=forms.TextInput(attrs={'placeholder': _('Full Name'), 'id': 'full_name'}),
    )
    agree_terms = forms.BooleanField(required=True, label=_("I agree to the Terms and Conditions"))
    identity_front = direct_document_field(
        "identity_front", _("National ID / Passport (Front)")
    )
    identity_back = direct_document_field(
        "identity_back", _("National ID / Passport (Back)")
    )
    payment = direct_document_field("payment", _("Payment Receipt (optional)"))
    profile = direct_document_field("profile", _("Profile Photo"))
    time_zone = forms.ChoiceField(label=_("Time zone"), choices=(), required=True)
    country = forms.ChoiceField(
        label=_("Country"),
        choices=country_choices(),
        required=True,
        widget=forms.Select(attrs={"id": "id_country", "data-country-select": "true"}),
    )

    class Meta:
        model = User
        fields = ["username", "password", "email", "phone", "priest_name", "priest_phone", "church", "city", "country", "education_or_job", "service", "identity_type", "identity_number", "time_zone"]
        widgets = {
            'username': forms.TextInput(attrs={'placeholder': _('Username'), 'id': 'username'}),
            'email': forms.EmailInput(attrs={'placeholder': _('Email'), 'id': 'email'}),
            'phone': forms.TextInput(attrs={'placeholder': _('Phone'), 'id': 'phone'}),
            'priest_name': forms.TextInput(attrs={'placeholder': _('Confessor Name'), 'id': 'priest_name'}),
            'priest_phone': forms.TextInput(attrs={'placeholder': _('Confessor Phone'), 'id': 'priest_phone'}),
            'church': forms.TextInput(attrs={'placeholder': _('Church'), 'id': 'church'}),
            'city': forms.TextInput(attrs={'placeholder': _('City'), 'id': 'city'}),
            'education_or_job': forms.TextInput(attrs={'placeholder': _('Educational qualification / occupation'), 'id': 'education_or_job'}),
            'service': forms.TextInput(attrs={'placeholder': _('Service (if any)'), 'id': 'service'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        labels = {
            "full_name": _("Full name"),
            "username": _("Username"),
            "password": _("Password"),
            "email": _("Email"),
            "phone": _("Phone"),
            "country": _("Country"),
            "city": _("City"),
            "education_or_job": _("Educational qualification / occupation"),
            "priest_name": _("Confessor Name"),
            "priest_phone": _("Confessor Phone"),
            "church": _("Church"),
            "service": _("Service (if any)"),
            "identity_type": _("Identity Type"),
            "identity_number": _("Identity Number"),
            "time_zone": _("Time zone"),
        }
        for field_name, label in labels.items():
            if field_name in self.fields:
                self.fields[field_name].label = label
        self.fields['time_zone'].choices = user_time_zone_choices()
        self.fields['time_zone'].initial = settings.TIME_ZONE
        self.fields['email'].required = False
        self.fields['full_name'].required = True
        self.fields['email'].label = _("Email")
        self.fields['phone'].label = _("Phone")
        self.fields['phone'].required = True
        self.fields['priest_name'].label = _("Confessor Name")
        self.fields['priest_name'].required = True
        self.fields['priest_phone'].label = _("Confessor Phone")
        self.fields['priest_phone'].required = True
        self.fields['church'].label = _("Church")
        self.fields['church'].required = True
        self.fields['city'].label = _("City")
        self.fields['city'].required = True
        self.fields['country'].label = _("Country")
        self.fields['country'].required = True
        self.fields['country'].initial = getattr(self.instance, "country", None) or "EG"
        self.fields['country'].widget.attrs.update({
            "data-search-placeholder": _("Search countries"),
            "aria-label": _("Search countries"),
        })
        self.fields['education_or_job'].label = _("Educational qualification / occupation")
        self.fields['education_or_job'].required = True
        self.fields['service'].label = _("Service (if any)")
        self.fields['service'].required = False
        self.fields['identity_type'].label = _("Identity Type")
        self.fields['identity_type'].required = True
        self.fields['identity_number'].label = _("Identity Number")
        self.fields['identity_number'].required = True
        self.order_fields([
            "full_name", "username", "password", "email", "phone", "country", "city",
            "education_or_job", "priest_name", "priest_phone", "church", "service",
            "identity_type", "identity_number", "time_zone", "identity_front", "identity_back",
            "payment", "profile", "agree_terms",
        ])

    def clean_full_name(self):
        full_name = " ".join((self.cleaned_data.get("full_name") or "").split())
        if len(full_name.split()) < 2:
            raise forms.ValidationError(_("Enter your full name."))
        return full_name

    def clean_phone(self):
        phone = self.cleaned_data.get("phone")
        if not phone:
            return phone
        return validate_unique_phone(phone, exclude_user_id=self.instance.pk)

    def clean_identity_number(self):
        identity_number = self.cleaned_data.get("identity_number")
        identity_type = self.cleaned_data.get("identity_type")
        if identity_type and identity_number:
            try:
                validate_identity_by_type(identity_type, identity_number)
            except ValidationError as e:
                raise forms.ValidationError(e.message if hasattr(e, 'message') else str(e))
        return identity_number

    def _provided(self, field_name: str) -> bool:
        """True when the field arrived as a file or as a direct-upload capability."""

        if self.cleaned_data.get(field_name):
            return True
        return bool((self.data.get(f"direct_upload_token_{field_name}") or "").strip())

    def clean(self):
        cleaned_data = super().clean()
        if not cleaned_data.get("agree_terms"):
            raise forms.ValidationError(_("You must agree to the Terms and Conditions."))
        for required_field in ("identity_front", "profile"):
            if not self._provided(required_field):
                self.add_error(required_field, _("This field is required."))
        identity_back = self._provided("identity_back")
        if cleaned_data.get("identity_type") == "national_id" and not identity_back:
            self.add_error("identity_back", _("The back of the National ID is required."))
        if cleaned_data.get("identity_type") == "passport" and identity_back:
            self.add_error("identity_back", _("A passport requires only the front document."))
        # Self-service password: the configured validators apply here. Admin
        # creation/editing intentionally keeps the "any length" rule, so
        # _set_password_if_provided is not changed.
        password = cleaned_data.get("password")
        if password:
            full_name = cleaned_data.get("full_name") or ""
            name_parts = full_name.split(" ")
            candidate = User(
                username=cleaned_data.get("username") or "",
                email=cleaned_data.get("email") or "",
                first_name=name_parts[0],
                last_name=" ".join(name_parts[1:]),
            )
            try:
                validate_password(password, user=candidate)
            except ValidationError as exc:
                for message in exc.messages:
                    self.add_error("password", message)
        return cleaned_data

    def save(self, commit=True):
        user = super().save(commit=False)
        name_parts = self.cleaned_data["full_name"].split()
        user.first_name = name_parts[0]
        user.last_name = " ".join(name_parts[1:])
        user.set_password(self.cleaned_data["password"])
        user.application_status = "pending"
        user.is_active = False
        user.qr_token = secrets.token_urlsafe(32)
        if commit:
            user.save()
        return user


class MissingApplicationDocumentsForm(forms.Form):
    """Self-service upload for signup documents that are still missing.

    The form only describes and validates the file inputs; the caller enforces
    self-only authorization, CSRF, transactions, and exact allowed-field checks.
    Existing documents are never replaceable here. The signup payment receipt
    is included when it is still missing; academic-year receipts use the
    separate ``AcademicPaymentForm`` below.
    """

    identity_front = forms.FileField(
        required=False,
        label=_("National ID / Passport (Front)"),
        validators=[validate_application_file],
    )
    identity_back = forms.FileField(
        required=False,
        label=_("National ID / Passport (Back)"),
        validators=[validate_application_file],
    )
    profile = forms.FileField(
        required=False,
        label=_("Profile Photo"),
        validators=[validate_application_file],
    )
    payment = forms.FileField(
        required=False,
        label=_("Payment Receipt"),
        validators=[validate_application_file],
    )

    def __init__(self, *args, **kwargs):
        instance = kwargs.pop("instance", None)
        super().__init__(*args, **kwargs)
        self.instance = instance
        # Maps each offered field name to its User document-key field. It
        # contains only the currently missing, eligible documents and mirrors
        # the remaining fields so the view never duplicates the rule.
        self.document_types = self._missing_document_types(instance)
        for field_name in list(self.fields):
            if field_name not in self.document_types:
                self.fields.pop(field_name)
        for document_type in self.document_types:
            self.fields[document_type].widget.attrs.update(
                {
                    "data-upload-purpose": "application_document",
                    "data-upload-document-type": document_type,
                    "data-upload-field": document_type,
                }
            )

    @staticmethod
    def _missing_document_types(instance):
        if instance is None:
            return {}
        mapping = {}
        if not getattr(instance, "identity_front_key", None):
            mapping["identity_front"] = "identity_front_key"
        if (
            getattr(instance, "identity_type", None) == "national_id"
            and not getattr(instance, "identity_back_key", None)
        ):
            mapping["identity_back"] = "identity_back_key"
        if not getattr(instance, "profile_image_key", None):
            mapping["profile"] = "profile_image_key"
        if not getattr(instance, "payment_key", None):
            mapping["payment"] = "payment_key"
        return mapping


class AcademicPaymentForm(forms.Form):
    """Upload one missing receipt for an authorized academic scope.

    The receipt may arrive either as a form file (transitional) or as a
    direct-upload capability token, so the field is optional here and the
    requirement is enforced in ``clean`` against whichever form was submitted.
    """

    academic_year_level = forms.ModelChoiceField(
        queryset=AcademicYearLevel.objects.none(),
        label=_("Academic year and level"),
        empty_label=None,
    )
    payment = forms.FileField(
        required=False,
        label=_("Payment Receipt"),
        validators=[validate_application_file],
        widget=forms.FileInput(
            attrs={
                "data-upload-purpose": "application_document",
                "data-upload-document-type": "payment",
                "data-upload-field": "payment",
            }
        ),
    )

    def __init__(self, *args, student=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.student = student
        if student is not None:
            self.fields["academic_year_level"].queryset = academic_payment_scopes_for_student(student)

    def clean(self):
        cleaned_data = super().clean()
        if not cleaned_data.get("payment") and not (
            self.data.get("direct_upload_token_payment") or ""
        ).strip():
            self.add_error("payment", _("This field is required."))
        return cleaned_data


class SignupDetailsForm(forms.ModelForm):
    """Self-service completion of missing signup details.

    The form never mutates the database itself: the caller owns self-only
    authorization, row locking, the transaction, session-hash refresh, and
    save invocation. Only currently missing signup fields plus email and
    password are editable; any nonblank signup value stays disabled so forged
    POST data cannot overwrite it. Username is an identity key and is never
    editable. ``has_editable_fields`` is always true for the own profile
    because email and password are always editable.
    """

    # Required at signup; any blank value becomes enabled and required.
    SIGNUP_REQUIRED_FIELDS = frozenset({
        "phone", "country", "city", "education_or_job", "priest_name",
        "priest_phone", "church", "identity_type", "identity_number", "time_zone",
    })

    password = forms.CharField(
        label=_("Password"),
        required=False,
        strip=False,
        widget=forms.PasswordInput(attrs={
            "placeholder": _("Password"),
            "autocomplete": "new-password",
        }),
    )
    full_name = forms.CharField(label=_("Full Name"), required=False)
    country = forms.ChoiceField(label=_("Country"), choices=country_choices(), required=False)
    identity_type = forms.ChoiceField(
        label=_("Identity Type"),
        choices=User.IDENTITY_TYPES,
        required=False,
    )
    time_zone = forms.ChoiceField(label=_("Time zone"), choices=(), required=False)

    class Meta:
        model = User
        # ``password`` is intentionally excluded: it is not a model-bound
        # form field here, so ``model_to_dict`` never seeds the stored hash
        # into initial and ``construct_instance`` never copies plaintext or a
        # blank value onto the instance. The declared field is merged into
        # the form below.
        fields = [
            "full_name", "username", "email", "phone", "country", "city",
            "education_or_job", "priest_name", "priest_phone", "church", "service",
            "identity_type", "identity_number", "time_zone",
        ]
        widgets = {
            "full_name": forms.TextInput(),
            "username": forms.TextInput(),
            "email": forms.EmailInput(),
            "phone": forms.TextInput(),
            "city": forms.TextInput(),
            "education_or_job": forms.TextInput(),
            "priest_name": forms.TextInput(),
            "priest_phone": forms.TextInput(),
            "church": forms.TextInput(),
            "service": forms.TextInput(),
            "identity_number": forms.TextInput(),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["username"].label = _("Username")
        self.fields["password"].label = _("Password")
        self.fields["email"].label = _("Email")
        self.fields["phone"].label = _("Phone")
        self.fields["city"].label = _("City")
        self.fields["education_or_job"].label = _("Educational qualification / occupation")
        self.fields["priest_name"].label = _("Confessor Name")
        self.fields["priest_phone"].label = _("Confessor Phone")
        self.fields["church"].label = _("Church")
        self.fields["service"].label = _("Service (if any)")
        self.fields["identity_number"].label = _("Identity Number")
        self.fields["full_name"].initial = self.instance.get_full_name()
        self.fields["time_zone"].choices = user_time_zone_choices()
        self.fields["time_zone"].initial = getattr(self.instance, "time_zone", None) or settings.TIME_ZONE
        current_country = getattr(self.instance, "country", None)
        if current_country and current_country not in dict(country_choices()):
            self.fields["country"].choices = [(current_country, current_country)] + list(self.fields["country"].choices)
        self.order_fields([
            "full_name", "username", "password", "email", "phone", "country", "city",
            "education_or_job", "priest_name", "priest_phone", "church", "service",
            "identity_type", "identity_number", "time_zone",
        ])
        full_name_editable = not (
            getattr(self.instance, "first_name", None)
            and getattr(self.instance, "last_name", None)
        )
        for field_name, field in self.fields.items():
            if field_name == "username":
                field.disabled = True
                field.required = False
            elif field_name in ("email", "password"):
                field.disabled = False
                field.required = False
            elif field_name == "full_name":
                field.disabled = not full_name_editable
                field.required = full_name_editable
            else:
                missing = not (getattr(self.instance, field_name, None) or "").strip()
                field.disabled = not missing
                field.required = (
                    field_name in self.SIGNUP_REQUIRED_FIELDS and missing
                )
        self.has_editable_fields = any(
            not field.disabled for field in self.fields.values()
        )

    def clean_full_name(self):
        full_name = " ".join((self.cleaned_data.get("full_name") or "").split())
        if self.fields["full_name"].disabled:
            # Disabled fields keep the stored full name; forged POST data is
            # never consulted for it.
            return full_name
        if len(full_name.split()) < 2:
            raise forms.ValidationError(_("Enter your full name."))
        return full_name

    def clean_password(self):
        password = self.cleaned_data.get("password")
        if password:
            try:
                validate_password(password, user=self.instance)
            except ValidationError as exc:
                raise forms.ValidationError(exc.messages)
        return password

    def clean_phone(self):
        phone = self.cleaned_data.get("phone")
        if not phone:
            return phone
        return validate_unique_phone(phone, exclude_user_id=self.instance.pk)

    def clean_identity_number(self):
        identity_number = self.cleaned_data.get("identity_number")
        identity_type = self.cleaned_data.get("identity_type")
        if identity_type and identity_number:
            try:
                validate_identity_by_type(identity_type, identity_number)
            except ValidationError as e:
                raise forms.ValidationError(e.message if hasattr(e, "message") else str(e))
        return identity_number

    def save(self, commit=True):
        user = super().save(commit=False)
        if not self.fields["full_name"].disabled:
            name_parts = self.cleaned_data["full_name"].split()
            user.first_name = name_parts[0]
            user.last_name = " ".join(name_parts[1:])
        _set_password_if_provided(user, self.cleaned_data.get("password"))
        if commit:
            user.save()
        return user


class AnnouncementForm(AwForm):
    """Validate one admin announcement draft without persistence work.

    This is a trust-boundary validator only. Admin authorization, active-year
    level validation, recipient resolution, and the inbox fan-out transaction
    belong to ``management_system.announcements``. Level choices are injected
    by the view so this form never queries the database during construction,
    and they represent only the active academic year's levels.
    """

    title = forms.CharField(
        required=True,
        label=_("Title"),
        max_length=255,
        error_messages={
            "required": _("Announcement title and body are required."),
            "max_length": _("Announcement titles must be 255 characters or fewer."),
        },
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "maxlength": 255,
                "dir": "auto",
                "autocomplete": "off",
            }
        ),
    )
    body = forms.CharField(
        required=True,
        label=_("Body"),
        max_length=4000,
        error_messages={
            "required": _("Announcement title and body are required."),
            "max_length": _("Announcement bodies must be 4,000 characters or fewer."),
        },
        widget=forms.Textarea(
            attrs={"class": "form-control", "rows": 5, "maxlength": 4000, "dir": "auto"}
        ),
    )
    action_label = forms.CharField(
        required=False,
        label=_("Action button label"),
        max_length=80,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "maxlength": 80,
                "dir": "auto",
                "autocomplete": "off",
            }
        ),
    )
    action_url = forms.CharField(
        required=False,
        label=_("Action button URL"),
        max_length=2048,
        help_text=_("Use a site path such as /en/courses/ or an http(s) URL."),
        widget=forms.URLInput(
            attrs={
                "class": "form-control",
                "maxlength": 2048,
                "inputmode": "url",
                "autocomplete": "off",
                "dir": "ltr",
            }
        ),
    )
    scheduled_for = forms.CharField(
        required=False,
        label=_("Send at (optional)"),
        help_text=_("Leave blank to send immediately, or choose a future Cairo date and time."),
        widget=forms.DateTimeInput(
            attrs={
                "type": "datetime-local",
                "dir": "ltr",
            }
        ),
    )
    levels = forms.MultipleChoiceField(
        required=False,
        label=_("Target levels"),
        help_text=_("With no level selected the announcement targets every active student."),
        error_messages={
            "invalid_choice": _("The selected level is not open in the active academic year."),
        },
        widget=forms.CheckboxSelectMultiple(),
    )

    def __init__(self, *args, level_choices=None, **kwargs):
        super().__init__(*args, **kwargs)
        if level_choices is not None:
            self.fields["levels"].choices = level_choices

    def _clean_required_text(self, field_name: str) -> str:
        value = (self.cleaned_data.get(field_name) or "").strip()
        if not value:
            raise ValidationError(
                _("Announcement title and body are required.")
            )
        return value

    def clean_title(self) -> str:
        return self._clean_required_text("title")

    def clean_body(self) -> str:
        return self._clean_required_text("body")

    def clean_scheduled_for(self):
        value = (self.cleaned_data.get("scheduled_for") or "").strip()
        if not value:
            return None
        try:
            scheduled = parse_application_datetime(value)
        except (TypeError, ValueError):
            raise ValidationError(_("Enter a valid date and time."))
        if scheduled <= timezone.now():
            raise ValidationError(_("Scheduled time must be in the future."))
        return scheduled

    def clean(self):
        cleaned_data = super().clean()
        try:
            action_label, action_url = clean_announcement_action(
                cleaned_data.get("action_label"),
                cleaned_data.get("action_url"),
            )
        except AnnouncementError as exc:
            raise ValidationError(str(exc)) from exc
        cleaned_data["action_label"] = action_label
        cleaned_data["action_url"] = action_url
        return cleaned_data


class StudentExperienceSettingsForm(AwModelForm):
    """Admin control over the global authenticated student experience."""

    class Meta:
        model = StudentExperienceSettings
        fields = ["mode"]
        widgets = {
            "mode": forms.Select(attrs={"class": "aw-select"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["mode"].label = _("Default student view")
        self.fields["mode"].help_text = _(
            "This is the default for students who inherit the global setting. "
            "Use the force action to apply it to every student and ignore per-account overrides."
        )


class QuizSettingsForm(AwModelForm):
    """Admin control over quiz submission and answer-release policy."""

    class Meta:
        model = QuizSettings
        fields = [
            "release_answers_to_unsolved",
            "require_all_answers",
            "exam_reminders_enabled",
            "exam_reminder_offsets",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["release_answers_to_unsolved"].label = _(
            "Release answers to students who did not submit"
        )
        self.fields["require_all_answers"].label = _(
            "Require every question to be answered"
        )
        self.fields["exam_reminders_enabled"].label = _(
            "Send exam reminders"
        )
        self.fields["exam_reminder_offsets"].label = _(
            "Reminder times before closing (hours)"
        )


class SignupSettingsForm(AwModelForm):
    """Admin control over the public signup form: open/close, titles, intake scope."""

    intake_scope = forms.ModelChoiceField(
        queryset=AcademicYearLevel.objects.none(),
        required=False,
        label=_("Intake academic scope"),
        empty_label=_("Automatic (active year's lowest level)"),
        help_text=_("Accepted applications enroll here. Empty means the active year's lowest level."),
    )

    class Meta:
        model = SignupSettings
        fields = [
            "is_open",
            "title_en", "title_ar", "subtitle_en", "subtitle_ar",
            "closed_title_en", "closed_title_ar",
            "closed_message_en", "closed_message_ar",
            "intake_scope",
        ]
        widgets = {
            "title_en": forms.TextInput(attrs={"class": "form-control", "maxlength": 200}),
            "title_ar": forms.TextInput(attrs={"class": "form-control", "maxlength": 200, "dir": "rtl"}),
            "subtitle_en": forms.Textarea(attrs={"class": "form-control", "rows": 2, "maxlength": 500}),
            "subtitle_ar": forms.Textarea(attrs={"class": "form-control", "rows": 2, "maxlength": 500, "dir": "rtl"}),
            "closed_title_en": forms.TextInput(attrs={"class": "form-control", "maxlength": 200}),
            "closed_title_ar": forms.TextInput(attrs={"class": "form-control", "maxlength": 200, "dir": "rtl"}),
            "closed_message_en": forms.Textarea(attrs={"class": "form-control", "rows": 4}),
            "closed_message_ar": forms.Textarea(attrs={"class": "form-control", "rows": 4, "dir": "rtl"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["is_open"].label = _("Signup form is open")
        self.fields["title_en"].label = _("Form title (English)")
        self.fields["title_ar"].label = _("Form title (Arabic)")
        self.fields["subtitle_en"].label = _("Form subtitle (English)")
        self.fields["subtitle_ar"].label = _("Form subtitle (Arabic)")
        self.fields["closed_title_en"].label = _("Closed page title (English)")
        self.fields["closed_title_ar"].label = _("Closed page title (Arabic)")
        self.fields["closed_message_en"].label = _("Closed page message (English)")
        self.fields["closed_message_ar"].label = _("Closed page message (Arabic)")
        self.fields["intake_scope"].queryset = AcademicYearLevel.objects.filter(
            academic_year__is_active=True,
        ).select_related("academic_year", "level").order_by(
            "level__ordering", "academic_year__ordering",
        )

    def clean_intake_scope(self):
        scope = self.cleaned_data.get("intake_scope")
        if scope and not scope.academic_year.is_active:
            raise forms.ValidationError(_("Select a scope in the active academic year."))
        return scope


class SnFormMixin:
    """Assign the student-next control classes without changing form rules."""

    _retired_classes = frozenset({
        "form-control",
        "form-select",
        "form-check-input",
        "form-control-sm",
        "form-select-sm",
        "is-invalid",
    })

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            widget = field.widget
            existing = set((widget.attrs.get("class") or "").split())
            existing.difference_update(self._retired_classes)
            if isinstance(widget, (forms.CheckboxInput, forms.CheckboxSelectMultiple)):
                existing.add("sn-check-input")
            elif isinstance(widget, forms.Select):
                existing.add("sn-select")
            elif isinstance(widget, forms.Textarea):
                existing.add("sn-textarea")
            elif isinstance(widget, forms.FileInput):
                existing.add("sn-file-input")
            else:
                existing.add("sn-input")
            widget.attrs["class"] = " ".join(sorted(existing))


class StudentSignupDetailsForm(SnFormMixin, SignupDetailsForm):
    """New-shell widget styling for the existing signup-details contract."""


class StudentMissingApplicationDocumentsForm(SnFormMixin, MissingApplicationDocumentsForm):
    """New-shell widget styling for the existing missing-document contract."""


class StudentAcademicPaymentForm(SnFormMixin, AcademicPaymentForm):
    """New-shell widget styling for the existing academic-payment contract."""


class QuizAppealForm(forms.Form):
    action = forms.ChoiceField(choices=[(key, key) for key in ("submit", "edit", "withdraw", "approve", "decline")])
    quiz = forms.IntegerField(min_value=1, max_value=2**63 - 1)
    appeal = forms.IntegerField(min_value=1, max_value=2**63 - 1)
    version = forms.IntegerField(min_value=1)
    reason = forms.CharField(max_length=1000)
    hours = forms.IntegerField(min_value=1, max_value=168)
    review_note = forms.CharField(max_length=1000, required=False)

    def __init__(self, data):
        super().__init__(data)
        action = data.get("action")
        for field, applicable in {
            "quiz": ("submit",), "appeal": ("edit", "withdraw", "approve", "decline"),
            "version": ("edit", "withdraw", "approve", "decline"),
            "reason": ("submit", "edit"), "hours": ("approve",), "review_note": ("approve", "decline"),
        }.items():
            if action not in applicable:
                del self.fields[field]
