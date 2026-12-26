from django.db import models
from django.contrib.auth.models import AbstractUser
from django.core.validators import MinValueValidator, MaxValueValidator
from django.utils import timezone
import uuid


FEED_VISIBILITY_CHOICES = [
    ('none', 'None'),
    ('all', 'Everyone'),
    ('approved', 'Approved'),
    ('liked', 'Liked'),
    ('matched', 'Matched'),
]


class User(AbstractUser):
    """Extended User model for the dating app"""
    MAX_BIO_LENGTH = 3000

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    profile_photo = models.URLField(max_length=500, null=True, blank=True)
    terms_and_privacy_accepted_at = models.DateTimeField(null=True, blank=True)
    allow_excluded_search = models.BooleanField(default=False)
    age = models.PositiveIntegerField(null=True, blank=True)
    date_of_birth = models.DateField(null=True, blank=True)
    height = models.PositiveIntegerField(help_text="Height in cm", null=True, blank=True)
    from_location = models.CharField(max_length=100, null=True, blank=True, help_text="Where the user is originally from")
    live = models.CharField(max_length=100, null=True, blank=True, help_text="Where the user currently lives")
    tagline = models.CharField(max_length=40, blank=True, help_text="Short tagline")
    bio = models.TextField(max_length=MAX_BIO_LENGTH, blank=True)
    last_active = models.DateTimeField(default=timezone.now)
    is_banned = models.BooleanField(default=False)
    email_verified = models.BooleanField(default=False)
    email_verified_at = models.DateTimeField(null=True, blank=True)
    email_verification_code_hash = models.CharField(max_length=128, blank=True, default='')
    email_verification_code_sent_at = models.DateTimeField(null=True, blank=True)
    email_verification_code_expires_at = models.DateTimeField(null=True, blank=True)
    email_verification_code_attempts = models.PositiveSmallIntegerField(default=0)
    is_admin = models.BooleanField(
        default=False,
        help_text="Grants access to internal dashboard features."
    )
    is_dummy = models.BooleanField(
        default=False,
        db_index=True,
        help_text=(
            "Seeded/simulated account rather than a real signup. Authoritative "
            "source of truth for dummy-ness -- do not infer it from the email "
            "domain. The background activity simulator uses this to decide which "
            "accounts it may act on."
        ),
    )
    is_disabled = models.BooleanField(
        default=False,
        db_index=True,
        help_text=(
            "Hidden from results, search, feed and messaging, and unable to sign in. "
            "Set by apply_active_limits; separate from is_active so it can be undone."
        ),
    )
    results_filters = models.JSONField(
        default=dict,
        blank=True,
        help_text="The Results filters this user last applied.",
    )
    ideal_match_questions = models.JSONField(
        null=True,
        blank=True,
        help_text=(
            "Question ids this user put in the Results 'My ideal match' section. Null until they "
            "change it, which shows every saved answer that leaves someone out. Taking a question "
            "off the section never changes the answer."
        ),
    )
    ban_reason = models.TextField(blank=True)
    ban_date = models.DateTimeField(null=True, blank=True)
    restriction_type = models.CharField(max_length=20, null=True, blank=True, help_text="temporary or permanent")
    restriction_duration = models.PositiveIntegerField(null=True, blank=True, help_text="Duration in days (for temporary)")
    restriction_reason = models.TextField(blank=True)
    restriction_reason_detail = models.TextField(blank=True, default='', help_text="Additional description for the restriction reason")
    restriction_date = models.DateTimeField(null=True, blank=True)
    questions_answered_count = models.PositiveIntegerField(default=0)
    require_answers_for_likes = models.BooleanField(
        default=False,
        help_text="If true, other users can only like this user after answering all of this user's required questions",
    )
    require_approval_for_likes = models.BooleanField(
        default=True,
        db_default=True,
        help_text="If true, other users can only like this user after this user has approved (or liked) them",
    )
    share_answers = models.CharField(
        max_length=16, choices=FEED_VISIBILITY_CHOICES, default='none',
        help_text="Who can see this user's looking-for answers on answers they share.",
    )
    feed_visibility_bio = models.CharField(
        max_length=16, choices=FEED_VISIBILITY_CHOICES, default='all',
        help_text="Who can see this user's bio-update activities in the feed.",
    )
    feed_visibility_photo = models.CharField(
        max_length=16, choices=FEED_VISIBILITY_CHOICES, default='all',
        help_text="Who can see this user's photo-added activities in the feed.",
    )
    feed_visibility_question = models.CharField(
        max_length=16, choices=FEED_VISIBILITY_CHOICES, default='all',
        help_text="Who can see this user's question-answered activities in the feed.",
    )
    note_visibility = models.CharField(
        max_length=16, choices=FEED_VISIBILITY_CHOICES, default='all',
        help_text="Who can see the free-text notes this user attaches to their Me answers.",
    )
    importance_exclusion_values = models.JSONField(
        default=list,
        blank=True,
        help_text="Exclude results where this user's Them importance is 5 and the other user's Them importance is in these values.",
    )

    @property
    def is_online(self):
        """User is considered online if active within last 5 minutes"""
        if not self.last_active:
            return False
        return (timezone.now() - self.last_active).total_seconds() < 300  # 5 minutes

    class Meta:
        db_table = 'users'


class UserRestrictionHistory(models.Model):
    """Audit history for user restrictions and bans."""

    END_REASON_CHOICES = [
        ('active', 'Active'),
        ('expired', 'Expired'),
        ('removed', 'Removed'),
        ('replaced', 'Replaced'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='restriction_history')
    restriction_type = models.CharField(max_length=20, help_text="temporary or permanent")
    duration_days = models.PositiveIntegerField(null=True, blank=True)
    reason = models.TextField(blank=True)
    reason_detail = models.TextField(blank=True, default='')
    restricted_at = models.DateTimeField()
    expires_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    end_reason = models.CharField(max_length=20, choices=END_REASON_CHOICES, default='active')
    moderator_notes = models.TextField(blank=True, default='')

    class Meta:
        db_table = 'user_restriction_history'
        ordering = ['-restricted_at']
        indexes = [
            models.Index(fields=['user', '-restricted_at'], name='restriction_hist_user_date'),
            models.Index(fields=['user', 'ended_at'], name='restriction_hist_active'),
        ]

    def __str__(self):
        return f"{self.user.username} {self.restriction_type} @ {self.restricted_at:%Y-%m-%d}"


class InviteCode(models.Model):
    """Single-use invite codes for account creation."""
    code = models.CharField(max_length=16, unique=True, db_index=True)
    is_used = models.BooleanField(default=False)
    used_by = models.OneToOneField(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='invite_code_used'
    )
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'invite_codes'
        indexes = [models.Index(fields=['code', 'is_used'])]

    def __str__(self):
        return f"{self.code} ({'used' if self.is_used else 'available'})"


class Tag(models.Model):
    """Tags for questions and user results"""
    TAG_CHOICES = [
        ('value', 'Value'),
        ('lifestyle', 'Lifestyle'),
        ('look', 'Look'),
        ('trait', 'Trait'),
        ('hobby', 'Hobby'),
        ('interest', 'Interest'),
    ]
    
    name = models.CharField(max_length=50, choices=TAG_CHOICES, unique=True)
    
    def __str__(self):
        return self.get_name_display()


class Question(models.Model):
    """Questions for the dating app"""

    QUESTION_TYPE_CHOICES = [
        ('basic', 'Basic'),
        ('four', 'Four'),
        ('grouped', 'Grouped'),
        ('double', 'Double'),
        ('triple', 'Triple'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    question_name = models.CharField(max_length=200, blank=True, help_text="Short name/identifier for the question")
    question_number = models.PositiveIntegerField(null=True, blank=True, help_text="Question number for ordering")
    group_number = models.PositiveIntegerField(null=True, blank=True, help_text="Group number for organizing questions into categories")
    group_name = models.CharField(max_length=200, blank=True, help_text="Group/category name for the question")
    group_name_text = models.TextField(blank=True, help_text="Detailed description or text for the group")
    question_type = models.CharField(max_length=20, choices=QUESTION_TYPE_CHOICES, default='basic', help_text="Type of question")
    text = models.TextField()
    tags = models.ManyToManyField(Tag, related_name='questions')
    is_required_for_match = models.BooleanField(default=False, help_text="Whether this question is required for matching")
    is_mandatory = models.BooleanField(default=False, help_text="Whether this is a mandatory question (1-10)")
    submitted_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, 
                                    related_name='submitted_questions', 
                                    help_text="User who submitted this question")
    is_approved = models.BooleanField(default=False, help_text="Whether the question is approved for use")
    is_disabled = models.BooleanField(
        default=False,
        db_index=True,
        help_text="Hidden from users and left out of compatibility. Set by apply_active_limits.",
    )
    skip_me = models.BooleanField(default=False, help_text="Whether to skip asking about me")
    skip_looking_for = models.BooleanField(default=False, help_text="Whether to skip asking about what I'm looking for")
    open_to_all_me = models.BooleanField(default=False, help_text="Whether I'm open to all options")
    open_to_all_looking_for = models.BooleanField(default=False, help_text="Whether I'm open to all options in a partner")
    is_group = models.BooleanField(default=False, help_text="Whether this question represents a group/category")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        # Optional questions always allow a user to accept any answer on the Them side.
        # OTA does not apply to the user's own (Me) answer for optional questions.
        if not self.is_mandatory:
            self.open_to_all_me = False
            self.open_to_all_looking_for = True
            if kwargs.get('update_fields') is not None:
                kwargs['update_fields'] = set(kwargs['update_fields']) | {
                    'open_to_all_me',
                    'open_to_all_looking_for',
                }
        super().save(*args, **kwargs)
    
    def __str__(self):
        return self.text[:50]


class QuestionNumberCounter(models.Model):
    """Counter for allocating unique question numbers atomically"""
    id = models.IntegerField(primary_key=True, default=1, editable=False)
    last_number = models.PositiveIntegerField(default=0, help_text="Last allocated question number")
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        db_table = 'question_number_counter'
        verbose_name = 'Question Number Counter'
        verbose_name_plural = 'Question Number Counter'
    
    def __str__(self):
        return f"Counter (last_number={self.last_number})"
    
    @classmethod
    def get_or_create_counter(cls):
        """Get or create the singleton counter instance"""
        counter, created = cls.objects.get_or_create(
            id=1,
            defaults={'last_number': 0}
        )
        return counter
    
    @classmethod
    def allocate_next_number(cls):
        """Atomically allocate the next question number"""
        from django.db import transaction
        with transaction.atomic():
            counter = cls.objects.select_for_update().get(pk=1)
            counter.last_number += 1
            counter.save(update_fields=['last_number'])
            return counter.last_number


class QuestionAnswer(models.Model):
    """Answers for questions"""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    question = models.ForeignKey(Question, on_delete=models.CASCADE, related_name='answers')
    value = models.CharField(max_length=10, help_text="Answer value (1, 2, 3, 4, 5)")
    answer_text = models.CharField(max_length=500, help_text="Answer text")
    order = models.PositiveIntegerField(default=0, help_text="Order of the answer")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        unique_together = ['question', 'value']
        ordering = ['order']
    
    def __str__(self):
        return f"{self.question.text[:30]} - {self.value}: {self.answer_text[:30]}"


class UserAnswer(models.Model):
    """User answers to questions"""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='answers')
    question = models.ForeignKey(Question, on_delete=models.CASCADE, related_name='user_answers')
    
    # Me answers (what I am)
    me_answer = models.PositiveIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(6)],
        help_text="1-5 for specific answers, 6 for 'open to all'"
    )
    me_open_to_all = models.BooleanField(default=False)
    me_importance = models.PositiveIntegerField(default=1, help_text="Importance level for this answer")
    me_share = models.BooleanField(default=True, help_text="Whether to share this answer")
    me_note = models.CharField(
        max_length=160,
        blank=True,
        default='',
        help_text="Free-text note the user attaches to their Me answer; visibility governed by User.note_visibility.",
    )
    me_note_updated_at = models.DateTimeField(null=True, blank=True)

    # Looking for answers (what I want in a partner)
    looking_for_answer = models.PositiveIntegerField(
        validators=[MinValueValidator(1), MaxValueValidator(6)],
        help_text="1-5 for specific answers, 6 for 'open to all'"
    )
    looking_for_open_to_all = models.BooleanField(default=False)
    looking_for_importance = models.PositiveIntegerField(default=1, help_text="Importance level for this answer")
    match_selected = models.BooleanField(null=True, default=None, help_text="Explicit match-chip selection in the stepped editor")
    looking_for_share = models.BooleanField(default=True, help_text="Whether to share this preference")
    excluded_answer_values = models.JSONField(
        default=list,
        blank=True,
        help_text="Current user's one-way result exclusions for this question; answer values 1-5 only."
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        unique_together = ['user', 'question']
        indexes = [
            models.Index(fields=['question', 'me_answer', 'user'], name='ua_question_me_user_idx'),
        ]
    
    def __str__(self):
        return f"{self.user.username} - {self.question.text[:30]}"


class UserRequiredQuestion(models.Model):
    """Questions a user marks as required for matching (independent of having answered them)."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='required_questions')
    question = models.ForeignKey(Question, on_delete=models.CASCADE, related_name='required_by_users')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ['user', 'question']
        db_table = 'api_userrequiredquestion'
        verbose_name = 'User required question'
        verbose_name_plural = 'User required questions'

    def __str__(self):
        return f"{self.user.username} requires {self.question.text[:30]}"


class SavedResultFilter(models.Model):
    """A named Results filter setup the user can reapply."""
    MAX_PER_USER = 20
    MAX_NAME_LENGTH = 40

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='saved_result_filters')
    name = models.CharField(max_length=MAX_NAME_LENGTH)
    filters = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['created_at']
        constraints = [
            models.UniqueConstraint(fields=['user', 'name'], name='saved_result_filter_unique_name'),
        ]

    def __str__(self):
        return f"{self.user.username}: {self.name}"


class Compatibility(models.Model):
    """Compatibility scores between users"""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user1 = models.ForeignKey(User, on_delete=models.CASCADE, related_name='compatibilities_as_user1')
    user2 = models.ForeignKey(User, on_delete=models.CASCADE, related_name='compatibilities_as_user2')
    
    overall_compatibility = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    compatible_with_me = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    im_compatible_with = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    
    mutual_questions_count = models.PositiveIntegerField(default=0)
    
    # Required compatibility fields
    required_overall_compatibility = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    required_compatible_with_me = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    required_im_compatible_with = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    required_mutual_questions_count = models.PositiveIntegerField(default=0)
    # Their Required: compatibility score using ONLY the other user's required questions (different per pair)
    their_required_compatibility = models.DecimalField(
        max_digits=5, decimal_places=2, default=0,
        help_text="Compatibility calculated only on user2's required questions (their required from user1's perspective)"
    )

    # Directional completeness ratios (what % of their required questions have I answered?)
    user1_required_completeness = models.DecimalField(
        max_digits=4, decimal_places=3, default=0,
        help_text="Of user2's answered required questions, what % did user1 also answer?"
    )
    user2_required_completeness = models.DecimalField(
        max_digits=4, decimal_places=3, default=0,
        help_text="Of user1's answered required questions, what % did user2 also answer?"
    )

    # DEPRECATED: Use user1_required_completeness and user2_required_completeness instead
    required_completeness_ratio = models.DecimalField(max_digits=4, decimal_places=3, default=0)
    
    last_calculated = models.DateTimeField(auto_now=True)
    
    class Meta:
        unique_together = ['user1', 'user2']
        verbose_name_plural = 'compatibilities'
        indexes = [
            # Fast lookups for user1 compatibility queries
            models.Index(fields=['user1', '-overall_compatibility'], name='compatibility_user1_score'),
            # Fast lookups for user2 compatibility queries
            models.Index(fields=['user2', '-overall_compatibility'], name='compatibility_user2_score'),
            # Combined index for filtering by compatibility score ranges
            models.Index(fields=['-overall_compatibility'], name='compatibility_score_idx'),
            # Fast lookups for specific user pairs
            models.Index(fields=['user1', 'user2'], name='compatibility_pair_idx'),
            # Fast lookups for last_calculated (for cache invalidation)
            models.Index(fields=['last_calculated'], name='compatibility_calculated_idx'),
        ]
    
    def __str__(self):
        return f"{self.user1.username} & {self.user2.username}"


class UserResult(models.Model):
    """Results/tags for other users - supports multiple tags per user pair"""
    RESULT_TAG_CHOICES = [
        ('approve', 'Approve'),
        ('approved_me', 'Approved Me'),
        ('hot', 'Hot'),
        ('maybe', 'Maybe'),
        ('like', 'Like'),
        ('liked', 'Liked'),
        ('liked_me', 'Liked Me'),
        ('matched', 'Matched'),
        ('save', 'Save'),
        ('saved', 'Saved'),
        ('not_approved', 'Not Approved'),
        ('hide', 'Hide'),
        ('hidden', 'Hidden'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='my_results')
    result_user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='results_from_others')
    tag = models.CharField(max_length=20, choices=RESULT_TAG_CHOICES)
    match_seen_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="On a 'like': when `user` was shown the match pop-up for this pair. Kept here, not in the browser, so it shows once per match on any device.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        # Changed: Allow multiple tags per user pair
        unique_together = ['user', 'result_user', 'tag']
        indexes = [
            models.Index(fields=['user', 'result_user'], name='userresult_user_pair_idx'),
            models.Index(fields=['user', 'tag'], name='userresult_user_tag_idx'),
        ]

    def __str__(self):
        return f"{self.user.username} tagged {self.result_user.username} as {self.tag}"


class Conversation(models.Model):
    """Conversation between two users"""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    participant1 = models.ForeignKey(User, on_delete=models.CASCADE, related_name='conversations_as_participant1')
    participant2 = models.ForeignKey(User, on_delete=models.CASCADE, related_name='conversations_as_participant2')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'conversations'
        ordering = ['-updated_at']
        indexes = [
            models.Index(fields=['participant1', 'participant2'], name='conv_participants_idx'),
            models.Index(fields=['-updated_at'], name='conv_updated_idx'),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['participant1', 'participant2'],
                name='unique_conversation_pair'
            )
        ]

    def __str__(self):
        return f"Conversation between {self.participant1.username} and {self.participant2.username}"

    def get_other_participant(self, user):
        """Get the other participant in the conversation"""
        if user == self.participant1:
            return self.participant2
        return self.participant1


class Message(models.Model):
    """Messages between users"""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name='messages', null=True, blank=True)
    sender = models.ForeignKey(User, on_delete=models.CASCADE, related_name='sent_messages')
    receiver = models.ForeignKey(User, on_delete=models.CASCADE, related_name='received_messages')
    content = models.TextField()
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'messages'
        ordering = ['created_at']
        indexes = [
            models.Index(fields=['conversation', 'created_at'], name='msg_conv_created_idx'),
            models.Index(fields=['receiver', 'is_read'], name='msg_receiver_read_idx'),
        ]

    def __str__(self):
        return f"{self.sender.username} -> {self.receiver.username}"


class Post(models.Model):
    """A user-authored feed post (text + up to 5 images)."""
    VISIBILITY_CHOICES = [
        ('all', 'Everyone'),
        ('approved', 'Approved'),
        ('liked', 'Liked'),
        ('matched', 'Matches'),
    ]

    MAX_BODY_LENGTH = 160

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    author = models.ForeignKey(User, on_delete=models.CASCADE, related_name='posts')
    body = models.TextField(max_length=MAX_BODY_LENGTH)
    visibility = models.CharField(max_length=16, choices=VISIBILITY_CHOICES, default='all')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    is_deleted = models.BooleanField(default=False)
    edited_count = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['-created_at'])]

    def __str__(self):
        return f"Post by {self.author.username} @ {self.created_at:%Y-%m-%d}"


class PostImage(models.Model):
    """Image attached to a post (max 5 per post)."""
    MAX_PER_POST = 5

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name='images')
    image_url = models.URLField(max_length=500)
    order = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['order']
        unique_together = [('post', 'order')]


class PostHashtag(models.Model):
    """Hashtag extracted from a post body (visual-only for now)."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name='hashtags')
    tag = models.CharField(max_length=64, db_index=True)

    class Meta:
        unique_together = [('post', 'tag')]


class PostRevision(models.Model):
    """Snapshot of a post body BEFORE each edit; newest first."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name='revisions')
    # Deliberately wider than Post.MAX_BODY_LENGTH: revisions hold bodies written
    # under older, longer limits and must stay readable.
    body = models.TextField(max_length=2000)
    edited_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-edited_at']


class PostReaction(models.Model):
    """Like or dislike on a post — one reaction per (user, post)."""
    KIND_CHOICES = [('like', 'Like'), ('dislike', 'Dislike')]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='post_reactions')
    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name='reactions')
    kind = models.CharField(max_length=8, choices=KIND_CHOICES)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [('user', 'post')]


class PostComment(models.Model):
    """A single-level comment on a post."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    post = models.ForeignKey(Post, on_delete=models.CASCADE, related_name='comments')
    author = models.ForeignKey(User, on_delete=models.CASCADE, related_name='post_comments')
    body = models.TextField(max_length=1000)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    is_deleted = models.BooleanField(default=False)

    class Meta:
        ordering = ['created_at']


class FeedActivity(models.Model):
    """System-generated activity item shown alongside posts in the feed."""
    KIND_CHOICES = [
        ('bio_updated', 'Bio updated'),
        ('photo_added', 'Photo added'),
        ('primary_photo_changed', 'Primary photo changed'),
        ('question_answered', 'Question answered'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='feed_activities')
    kind = models.CharField(max_length=32, choices=KIND_CHOICES)
    payload = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['-created_at']),
            models.Index(fields=['user', '-created_at']),
        ]


class UserPicture(models.Model):
    """A photo in a user's gallery (up to 5 per user; order 0 is the primary thumbnail)."""
    MAX_PER_USER = 5

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='pictures')
    image_url = models.URLField(max_length=500)
    order = models.PositiveSmallIntegerField(default=0, help_text="0 = primary thumbnail")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['order', 'created_at']
        unique_together = [('user', 'order')]

    def __str__(self):
        return f"{self.user.username} pic #{self.order}"


class PromptTemplate(models.Model):
    """Reusable prompt bank item users can answer with text, voice, video, or poll."""
    CATEGORY_CHOICES = [
        ('about', 'About You'),
        ('values', 'Values'),
        ('lifestyle', 'Lifestyle'),
        ('fun', 'Fun'),
        ('dating', 'Dating'),
        ('deeper', 'Deeper'),
        ('opinion', 'Opinion'),
        ('interactive', 'Interactive'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    text = models.CharField(max_length=160, unique=True)
    category = models.CharField(max_length=32, choices=CATEGORY_CHOICES, default='about')
    is_active = models.BooleanField(default=True)
    order = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['order', 'text']

    def __str__(self):
        return self.text


class UserProfilePrompt(models.Model):
    """A prompt displayed on a user's profile."""
    PROMPT_TYPE_CHOICES = [
        ('written', 'Written'),
        ('voice', 'Voice'),
        ('video', 'Video'),
        ('poll', 'Poll'),
    ]

    MAX_WRITTEN_PER_USER = 3
    MAX_PER_USER = 6
    MAX_WRITTEN_CHARS = 150
    MAX_MEDIA_SECONDS = 30
    POLL_OPTION_COUNT = 3
    MAX_POLL_COMMENT_CHARS = 200

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='profile_prompts')
    template = models.ForeignKey(PromptTemplate, on_delete=models.PROTECT, related_name='user_prompts')
    prompt_type = models.CharField(max_length=16, choices=PROMPT_TYPE_CHOICES)
    order = models.PositiveSmallIntegerField(default=0)
    written_answer = models.CharField(max_length=MAX_WRITTEN_CHARS, blank=True)
    media_url = models.URLField(max_length=1000, blank=True)
    media_duration_seconds = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    poll_options = models.JSONField(default=list, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['order', 'created_at']
        unique_together = [('user', 'order')]
        indexes = [
            models.Index(fields=['user', 'is_active', 'order'], name='profile_prompt_user_idx'),
        ]

    def __str__(self):
        return f"{self.user.username} {self.prompt_type} prompt #{self.order}"


class PromptPollVote(models.Model):
    """Private vote/comment on a prompt poll."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    prompt = models.ForeignKey(UserProfilePrompt, on_delete=models.CASCADE, related_name='poll_votes')
    voter = models.ForeignKey(User, on_delete=models.CASCADE, related_name='prompt_poll_votes')
    selected_option_index = models.PositiveSmallIntegerField()
    comment = models.TextField(max_length=UserProfilePrompt.MAX_POLL_COMMENT_CHARS, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [('prompt', 'voter')]
        ordering = ['-updated_at']
        indexes = [
            models.Index(fields=['prompt', 'voter'], name='poll_vote_prompt_voter_idx'),
            models.Index(fields=['prompt', '-updated_at'], name='poll_vote_prompt_date_idx'),
        ]

    def __str__(self):
        return f"{self.voter.username} voted on {self.prompt_id}"


class PictureModeration(models.Model):
    """Picture moderation queue"""
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='picture_moderations')
    picture = models.ImageField(upload_to='moderation_queue/', null=True, blank=True)
    picture_url = models.URLField(max_length=500, null=True, blank=True, help_text="Azure Blob Storage URL for the picture")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    moderator_notes = models.TextField(blank=True)
    submitted_at = models.DateTimeField(auto_now_add=True)
    moderated_at = models.DateTimeField(null=True, blank=True)
    moderated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='moderated_pictures')

    def __str__(self):
        return f"{self.user.username} - {self.status}"


class UserReport(models.Model):
    """Reported users queue"""
    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('investigating', 'Investigating'),
        ('resolved', 'Resolved'),
        ('dismissed', 'Dismissed'),
    ]

    REASON_CATEGORY_CHOICES = [
        ('fake_profile', 'Fake Profile'),
        ('inappropriate_photos', 'Inappropriate Photos'),
        ('harassment', 'Harassment'),
        ('spam', 'Spam'),
        ('offensive_language', 'Offensive Language'),
        ('scam_fraud', 'Scam / Fraud'),
        ('underage_user', 'Underage User'),
        ('other', 'Other'),
        ('admin_restriction', 'Admin Restriction'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    reporter = models.ForeignKey(User, on_delete=models.CASCADE, related_name='reports_made')
    reported_user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='reports_received')
    reason_category = models.CharField(max_length=30, choices=REASON_CATEGORY_CHOICES, default='other')
    reason = models.TextField(blank=True)
    evidence = models.TextField(blank=True, help_text="Additional evidence or context")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    moderator_notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='resolved_reports')
    
    def __str__(self):
        return f"{self.reporter.username} reported {self.reported_user.username}"


class UserOnlineStatus(models.Model):
    """Track user online status"""
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='online_status')
    is_online = models.BooleanField(default=False)
    last_seen = models.DateTimeField(default=timezone.now)
    last_activity = models.DateTimeField(default=timezone.now)
    
    def __str__(self):
        return f"{self.user.username} - {'Online' if self.is_online else 'Offline'}"


class UserTag(models.Model):
    """User tags for other users (approve, hot, maybe, liked, etc.)"""
    TAG_CHOICES = [
        ('approve', 'Approve'),
        ('approved_me', 'Approved Me'),
        ('hot', 'Hot'),
        ('maybe', 'Maybe'),
        ('liked', 'Liked'),
        ('liked_me', 'Liked Me'),
        ('matched', 'Matched'),
        ('saved', 'Saved'),
        ('not_approved', 'Not Approved'),
        ('hidden', 'Hidden'),
    ]
    
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='tags_given')
    tagged_user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='tags_received')
    tag = models.CharField(max_length=20, choices=TAG_CHOICES)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        unique_together = ['user', 'tagged_user', 'tag']
        verbose_name = 'User Tag'
        verbose_name_plural = 'User Tags'
    
    def __str__(self):
        return f"{self.user.username} tagged {self.tagged_user.username} as {self.tag}"


class Controls(models.Model):
    """App-wide control values for configuration"""
    adjust = models.FloatField(
        default=5.0,
        help_text="Adjustment factor for calculations"
    )
    exponent = models.FloatField(
        default=2.0,
        help_text="Exponent value for calculations"
    )
    ota = models.FloatField(
        default=0.5,
        help_text="OTA (Open To All) weight factor",
        validators=[MinValueValidator(0.0), MaxValueValidator(1.0)]
    )
    auto_updater_enabled = models.BooleanField(
        default=True,
        help_text="Master switch for the background activity simulator. When off, "
                  "the simulator does nothing at all."
    )
    auto_answer_required_enabled = models.BooleanField(
        default=True,
        help_text="Switch for the simulator's required-question catch-up. When off, "
                  "feed activity is still simulated but no required questions are "
                  "auto-answered."
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Control Settings'
        verbose_name_plural = 'Control Settings'

    def __str__(self):
        return f"Controls (adjust={self.adjust}, exponent={self.exponent}, ota={self.ota})"

    @classmethod
    def get_current(cls):
        """Get the current control settings, creating default if none exists"""
        controls, created = cls.objects.get_or_create(
            id=1,  # Always use ID 1 for the single controls instance
            defaults={
                'adjust': 5.0,
                'exponent': 2.0,
                'ota': 0.5,
                'auto_updater_enabled': True,
                'auto_answer_required_enabled': True,
            }
        )
        return controls


class CompatibilityJob(models.Model):
    """Queue entry for recomputing compatibility scores for a user"""

    STATUS_PENDING = 'pending'
    STATUS_PROCESSING = 'processing'
    STATUS_COMPLETED = 'completed'
    STATUS_FAILED = 'failed'

    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_PROCESSING, 'Processing'),
        (STATUS_COMPLETED, 'Completed'),
        (STATUS_FAILED, 'Failed'),
    ]

    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name='compatibility_job'
    )
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_PENDING,
        db_index=True
    )
    attempts = models.PositiveIntegerField(default=0)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    error_message = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f"CompatibilityJob(user={self.user_id}, status={self.status})"


class DailyMetric(models.Model):
    """Daily aggregated metrics for dashboard charts"""
    date = models.DateField(unique=True, db_index=True)

    # User metrics
    total_users = models.IntegerField(default=0)
    new_users = models.IntegerField(default=0)
    active_users = models.IntegerField(default=0)  # Users who logged in that day

    # Activity metrics
    total_approves = models.IntegerField(default=0)
    total_likes = models.IntegerField(default=0)
    total_matches = models.IntegerField(default=0)

    # Engagement metrics
    questions_answered = models.IntegerField(default=0)
    messages_sent = models.IntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'daily_metrics'
        ordering = ['-date']

    def __str__(self):
        return f"Metrics for {self.date}"


class RestrictedWord(models.Model):
    """Words that are not allowed in user-generated content"""
    SEVERITY_CHOICES = [
        ('high', 'High'),
        ('medium', 'Medium'),
        ('low', 'Low'),
    ]

    word = models.CharField(max_length=100, unique=True, db_index=True, help_text="Restricted word (stored in lowercase)")
    severity = models.CharField(max_length=10, choices=SEVERITY_CHOICES, default='high', help_text="Severity level of the restriction")
    is_active = models.BooleanField(default=True, db_index=True, help_text="Whether this restriction is currently active")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'restricted_words'
        ordering = ['word']
        indexes = [
            models.Index(fields=['is_active', 'word'], name='restricted_word_active_idx'),
        ]

    def save(self, *args, **kwargs):
        # Always store words in lowercase for case-insensitive matching
        self.word = self.word.lower().strip()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.word} ({self.severity})"


class Notification(models.Model):
    """Notifications for user actions (approve, like, match, notes, prompt polls, question prompts)."""
    NOTIFICATION_TYPE_CHOICES = [
        ('approve', 'Approve'),
        ('like', 'Like'),
        ('match', 'Match'),
        ('note', 'Note'),
        ('prompt_poll', 'Prompt Poll'),
        ('question_prompt', 'Question Prompt'),
    ]

    # Cap on user-authored notes sent with a like. Admin broadcasts use a
    # separate path and are not bound by it.
    MAX_USER_NOTE_LENGTH = 200

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    recipient = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notifications_received')
    sender = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notifications_sent')
    notification_type = models.CharField(max_length=20, choices=NOTIFICATION_TYPE_CHOICES)
    note = models.TextField(blank=True, null=True)
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    related_user_result = models.ForeignKey(UserResult, on_delete=models.CASCADE, null=True, blank=True, related_name='notifications')
    related_prompt_poll_vote = models.ForeignKey(
        PromptPollVote,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='notifications',
    )
    related_question = models.ForeignKey(
        Question,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='notifications',
        help_text="For question_prompt: the question the sender asked the recipient to answer.",
    )

    class Meta:
        db_table = 'notifications'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['recipient', 'is_read'], name='notif_recip_read_idx'),
            models.Index(fields=['recipient', '-created_at'], name='notif_recip_date_idx'),
        ]

    def __str__(self):
        return f"{self.sender.username} {self.notification_type} {self.recipient.username}"


class MatchPreference(models.Model):
    """An explicit ideal-match range, including preferences entered before a Me answer."""
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    question = models.ForeignKey(Question, on_delete=models.CASCADE)
    minimum = models.PositiveSmallIntegerField()
    maximum = models.PositiveSmallIntegerField()
    importance = models.PositiveSmallIntegerField(default=3)
    note = models.CharField(max_length=160, blank=True, default="")

    class Meta:
        unique_together = [('user', 'question')]
