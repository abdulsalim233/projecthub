from django import forms
from django import forms
import os
import re
from django.contrib.auth.forms import UserCreationForm, AuthenticationForm
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from . models import *


MAX_COMPLAINT_ATTACHMENTS = 5
MAX_COMPLAINT_ATTACHMENT_SIZE = 10 * 1024 * 1024
BLOCKED_COMPLAINT_EXTENSIONS = {
    ".apk", ".app", ".bat", ".bash", ".cmd", ".com", ".dll", ".dylib",
    ".exe", ".hta", ".htm", ".html", ".jar", ".js", ".mjs", ".msi",
    ".php", ".ps1", ".py", ".pyc", ".scr", ".sh", ".so", ".svg",
}


class MultipleFileInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class ComplaintAttachmentField(forms.FileField):
    widget = MultipleFileInput

    def clean(self, data, initial=None):
        files = list(data) if isinstance(data, (list, tuple)) else ([data] if data else [])
        if len(files) > MAX_COMPLAINT_ATTACHMENTS:
            raise ValidationError(f"Attach no more than {MAX_COMPLAINT_ATTACHMENTS} files.")

        cleaned_files = []
        for uploaded_file in files:
            cleaned_file = super().clean(uploaded_file, initial)
            if cleaned_file.size > MAX_COMPLAINT_ATTACHMENT_SIZE:
                raise ValidationError("Each attachment must be 10 MB or smaller.")
            extension = os.path.splitext(cleaned_file.name)[1].casefold()
            if extension in BLOCKED_COMPLAINT_EXTENSIONS:
                raise ValidationError(f"Files with the {extension} extension cannot be attached.")
            cleaned_files.append(cleaned_file)
        return cleaned_files


class ComplaintForm(forms.ModelForm):
    payment_reference = forms.CharField(
        required=False,
        max_length=100,
        label="transaction id (reference)",
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": "Optional transaction reference on receipt"}),
    )
    project_reference = forms.IntegerField(
        required=False,
        min_value=1,
        label="Project ID",
        help_text="Optional. Find the ID at the end of the project details URL.",
        widget=forms.NumberInput(attrs={"class": "form-control", "placeholder": "Optional project ID"}),
    )
    attachments = ComplaintAttachmentField(
        required=False,
        label="Support files",
        help_text="Up to 5 files, 10 MB each. Executable files are not accepted.",
        widget=MultipleFileInput(attrs={"class": "form-control", "multiple": True}),
    )

    class Meta:
        model = Complaint
        fields = ("category", "subject", "description")
        widgets = {
            "category": forms.Select(attrs={"class": "form-select"}),
            "subject": forms.TextInput(attrs={"class": "form-control", "maxlength": 200}),
            "description": forms.Textarea(attrs={"class": "form-control", "rows": 6}),
        }

    def __init__(self, *args, user=None, **kwargs):
        self.user = user
        self.related_payment = None
        self.related_project = None
        super().__init__(*args, **kwargs)
        self.order_fields(("category", "subject", "description", "payment_reference", "project_reference", "attachments"))

    def clean(self):
        cleaned_data = super().clean()
        category = cleaned_data.get("category")
        payment_reference = (cleaned_data.get("payment_reference") or "").strip()
        project_reference = cleaned_data.get("project_reference")

        if category == Complaint.Category.PAYMENT:
            if project_reference:
                self.add_error("project_reference", "Use a project complaint to reference a project.")
            if payment_reference and self.user:
                self.related_payment = Payment.objects.filter(
                    transaction_id=payment_reference,
                ).filter(
                    Q(bought_by=self.user) | Q(project__uploaded_by=self.user)
                ).select_related("project").first()
                if self.related_payment is None:
                    self.add_error("payment_reference", "We could not find a matching payment you are allowed to report.")
        elif category == Complaint.Category.PROJECT:
            if payment_reference:
                self.add_error("payment_reference", "Use a payment complaint to reference a transaction.")
            if project_reference and self.user:
                self.related_project = Project.objects.filter(pk=project_reference).filter(
                    Q(approve=True, is_deleted=False)
                    | Q(uploaded_by=self.user)
                    | Q(payments__bought_by=self.user)
                ).distinct().first()
                if self.related_project is None:
                    self.add_error("project_reference", "We could not find a project you are allowed to report.")
        return cleaned_data

class CustomUserCreationForm(UserCreationForm):
    email = forms.EmailField(required=True, widget=forms.EmailInput(attrs={
        'class': 'form-control',
        'placeholder': 'Enter your email'
    }))
    
    phone = forms.CharField(max_length=10, required=True, widget=forms.TextInput(attrs={
        'class': 'form-control',
        'placeholder': 'Enter your phone number'
    }))
    
    password1 = forms.CharField(widget=forms.PasswordInput(attrs={
        'class': 'form-control',
        'placeholder': 'Enter password'
    }))
    
    password2 = forms.CharField(widget=forms.PasswordInput(attrs={
        'class': 'form-control',
        'placeholder': 'Confirm password'
    }))
    
    profile_pic = forms.ImageField(
        required=False,
        widget=forms.FileInput(attrs={'class': 'form-control'})
    )

    class Meta:
        model = CustomUser
        fields = ('username', 'email', 'phone', 'password1', 'password2',
                 'first_name', 'last_name', 'profile_pic')
        
        widgets={
            'username':forms.TextInput(attrs={'class':'form-control','placeholder':'username'}),
            'first_name':forms.TextInput(attrs={'class':'form-control','placeholder':'first name'}),
            'last_name':forms.TextInput(attrs={'class':'form-control','placeholder':'last name'}),
        } 

    def clean_email(self):
        email = self.cleaned_data['email'].strip()
        if CustomUser.objects.filter(email__iexact=email).exists():
            raise ValidationError('An account with this email already exists.')
        return email

    def clean_phone(self):
        phone = self.cleaned_data['phone'].strip()
        if not phone:
            raise ValidationError('Enter your phone number.')
        if CustomUser.objects.filter(phone=phone).exists():
            raise ValidationError('An account already uses this phone number.')
        return phone

class CustomAuthenticationForm(AuthenticationForm):
    username = forms.CharField(widget=forms.TextInput(attrs={
        'class': 'form-control',
        'placeholder': 'Username or Email'
    }))
    
    password = forms.CharField(widget=forms.PasswordInput(attrs={
        'class': 'form-control',
        'placeholder': 'Password'
    }))


class CustomProjectsForm(forms.ModelForm):

    project_category = forms.ModelChoiceField(
        queryset=projectcategory.objects.all(), 
        empty_label="---select category---",
        label="Project category"
    )

    class Meta:
        model=CustomProjects 
        fields=['project_title','project_description','project_category',
               'Technologies','estimated_budget','deadline','contact_info'] 

        widgets = {
            'project_title': forms.TextInput(attrs={
                'placeholder': 'project title',
                'style': 'padding-left: 30px;',
                'class': 'form-control'
            }),
            'project_description': forms.Textarea(attrs={
                'placeholder': 'Your project description',
                'style': 'padding-left: 30px;',
                'class': 'form-control'
            }), 
            'deadline': forms.DateInput(attrs={
                'type': 'date',
                'style': 'padding-left: 30px;',
                'class': 'form-control'
            }),
            'departure_time': forms.TimeInput(attrs={
                'type': 'time',
                'style': 'padding-left: 30px;',
                'class': 'form-control'
            }),
            'estimated_budget': forms.NumberInput(attrs={
                'placeholder': 'your budget',
                'style': 'padding-left: 30px;',
                'class': 'form-control'
            }), 
            'Technologies': forms.TextInput(attrs={
                'placeholder': 'Techonologies u want to used build, Its optional',
                'style': 'padding-left: 30px;',
                'class': 'form-control'
            }),  
            'contact_info': forms.TextInput(attrs={
                'placeholder': 'Contact information eg. email,phone number ect',
                'style': 'padding-left: 30px;',
                'class': 'form-control'
            }),
             
        }
    
    def clean(self):
        clean_data=super().clean() 
        budget=clean_data.get('estimated_budget') 
        if budget < 100:
            self.add_error('estimated_budget','Masa the amount you entered can not build any project so add some')
        return clean_data 
    
    def __init__(self, *args, **kwargs):
            super(CustomProjectsForm, self).__init__(*args, **kwargs)
            self.fields["contact_info"].disabled = True
    
 
 
class DeveloperProjectUploadForm(forms.ModelForm):
    agreement = forms.BooleanField(
        required=True,
        initial=False,
        widget=forms.CheckboxInput(attrs={'id': 'agreement-checkbox'})
    )
    
    class Meta:
        model = Project
        fields = [
            'name', 'category', 'description', 'price', 'course',
            'file', 'projectImage1', 'projectImage2', 'projectImage3',
            'features', 'tech_stack', 'demo_link', 'agreement'
        ]  
        widgets = {
            'description': forms.Textarea(attrs={'rows': 4, 'class': 'form-control'}),
            'features': forms.Textarea(attrs={'rows': 3, 'class': 'form-control'}),
            'name': forms.TextInput(attrs={'class': 'form-control'}),
            'price': forms.NumberInput(attrs={'class': 'form-control'}),
            'tech_stack': forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': 'Python, Django, PostgreSQL',
                'aria-describedby': 'tech-stack-help',
            }),
            'demo_link': forms.URLInput(attrs={'class': 'form-control'}),
            'category': forms.Select(attrs={'class': 'form-control'}),
            'course': forms.Select(attrs={'class': 'form-control'}),
            'file': forms.FileInput(attrs={'class': 'form-control'}),
            'projectImage1': forms.FileInput(attrs={'class': 'form-control'}),
            'projectImage2': forms.FileInput(attrs={'class': 'form-control'}),
            'projectImage3': forms.FileInput(attrs={'class': 'form-control'}),
        }

    def clean_tech_stack(self):
        raw_value = self.cleaned_data.get('tech_stack') or ''
        entries = re.split(r"[,;\n]+", raw_value)
        cleaned_entries = []
        seen = set()
        for entry in entries:
            item = entry.strip()
            if item and item.casefold() not in seen:
                cleaned_entries.append(item)
                seen.add(item.casefold())
        return ', '.join(cleaned_entries)
  

#  EDIT PROFILE
class ProfileEditForm(forms.ModelForm):
    phone = forms.CharField(
        max_length=10,
        required=True,
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'autocomplete': 'tel',
            'placeholder': 'Enter your phone number',
        }),
    )
    school_name = forms.CharField(
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={
            'class': 'form-control',
            'autocomplete': 'organization',
            'placeholder': 'Enter your school (optional)',
        }),
    )

    class Meta:
        model = CustomUser 
        fields = ['username', 'email', 'phone', 'profile_pic', 'first_name', 'last_name']
        widgets = {
            'username': forms.TextInput(attrs={'class': 'form-control'}),
            'first_name': forms.TextInput(attrs={'class': 'form-control'}),
            'last_name': forms.TextInput(attrs={'class': 'form-control'}),
            'email': forms.EmailInput(attrs={'class': 'form-control'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk and self.instance.school_id:
            self.fields['school_name'].initial = self.instance.school.name

    def clean_email(self):
        email = self.cleaned_data['email'].strip()
        if CustomUser.objects.filter(email__iexact=email).exclude(pk=self.instance.pk).exists():
            raise ValidationError('That email address is already used by another account.')
        return email

    def clean_phone(self):
        phone = self.cleaned_data['phone'].strip()
        if not phone:
            raise ValidationError('Enter your phone number.')
        if CustomUser.objects.filter(phone=phone).exclude(pk=self.instance.pk).exists():
            raise ValidationError('That phone number is already used by another account.')
        return phone

    def clean_school_name(self):
        return self.cleaned_data.get('school_name', '').strip()

    def save(self, commit=True):
        user = super().save(commit=False)
        if commit:
            with transaction.atomic():
                user.school = self._get_school()
                user.save()
                self.save_m2m()
        else:
            self.save_m2m = self._save_m2m_with_school
        return user

    def _get_school(self):
        school_name = self.cleaned_data.get('school_name', '')
        if not school_name:
            return None
        school = Schools.objects.filter(name__iexact=school_name).only('pk').order_by('pk').first()
        return school or Schools.objects.create(name=school_name)

    def _save_m2m_with_school(self):
        self._save_m2m()
        self.instance.school = self._get_school()
        self.instance.save(update_fields=['school'])

        

