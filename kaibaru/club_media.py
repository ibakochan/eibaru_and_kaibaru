"""Club pictures and the single header video stored in cloud storage."""

FREE_IMAGE_LIMIT = 100
SLATE_IMAGE_LIMIT = FREE_IMAGE_LIMIT
# Lesson photos and salon course photos share one pile per club.
CATALOG_IMAGE_LIMIT = FREE_IMAGE_LIMIT
NEWS_KEEP = 20  # per news category
NEWS_CATEGORY_LIMIT = 10
NEWS_CATEGORY_NAME_MAX = 30
IMAGE_MAX_BYTES = 5 * 1024 * 1024
VIDEO_MAX_BYTES = 25 * 1024 * 1024
VIDEO_CONTENT_TYPES = {"video/mp4", "video/webm"}
# The browser sends the video straight to cloud storage. The signed token ties
# the finished file back to the club that asked for the upload.
VIDEO_UPLOAD_SALT = "club-video-upload"
VIDEO_UPLOAD_MAX_AGE = 7 * 24 * 60 * 60
# Each upload gets a new file name, so browsers may keep a copy for a year.
VIDEO_CACHE_CONTROL = "public, max-age=31536000, immutable"
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".heic", ".heif"}

def media_image_limit(club):
    """Gallery and lesson photos stay at 100 until the club is subscribed."""
    if getattr(club, "subscription_active", False):
        return None
    return FREE_IMAGE_LIMIT


def slate_image_limit_message(limit):
    return f"このサイトの画像は{limit}枚までです。"


def catalog_image_limit_message(limit):
    return f"レッスンとコースの画像は合わせて{limit}枚までです。"


IMAGE_LIMIT_MESSAGE = slate_image_limit_message(FREE_IMAGE_LIMIT)
CATALOG_IMAGE_LIMIT_MESSAGE = catalog_image_limit_message(FREE_IMAGE_LIMIT)
IMAGE_SIZE_MESSAGE = "画像は5MBまでです。"
VIDEO_SECTION_MESSAGE = "動画セクションは1つまでです。"
VIDEO_SIZE_MESSAGE = "動画は25MBまでです。"
VIDEO_TYPE_MESSAGE = "動画は mp4 か webm にしてください。"
VIDEO_UPLOAD_FAILED_MESSAGE = "動画をアップロードできませんでした。"


def video_content_type(content_type, filename):
    """The stored content type for an accepted video, or None."""
    content_type = str(content_type or "").split(";")[0].strip().lower()
    if content_type in VIDEO_CONTENT_TYPES:
        return content_type
    filename = str(filename or "").lower()
    if filename.endswith(".mp4"):
        return "video/mp4"
    if filename.endswith(".webm"):
        return "video/webm"
    return None


def catalog_picture_count(club_id):
    """Stored lesson pictures plus stored course pictures for one club."""
    from django.db.models import Q

    from .models import Lesson, ServiceCourse

    stored = ~Q(picture__isnull=True) & ~Q(picture="")
    lessons = Lesson.objects.filter(stored, club_id=club_id).count()
    courses = ServiceCourse.objects.filter(stored, club_id=club_id).count()
    return lessons + courses


def catalog_image_limit_for(club_id):
    from .models import Club

    club = Club.objects.filter(pk=club_id).only("subscription_active").first()
    return media_image_limit(club)


def catalog_picture_block_message(club_id, *, already_has_picture):
    """A replacement keeps the same slot. A first picture needs a free one."""
    if already_has_picture:
        return None
    limit = catalog_image_limit_for(club_id)
    if limit is not None and catalog_picture_count(club_id) >= limit:
        return catalog_image_limit_message(limit)
    return None


def new_catalog_picture_rejected(club_id, *, already_has_picture):
    return catalog_picture_block_message(club_id, already_has_picture=already_has_picture) is not None


def uploaded_image_too_large(uploaded):
    size = getattr(uploaded, "size", 0) or 0
    if size <= IMAGE_MAX_BYTES:
        return False
    content_type = (getattr(uploaded, "content_type", "") or "").split(";")[0].strip().lower()
    if content_type.startswith("image/"):
        return True
    name = (getattr(uploaded, "name", "") or "").lower()
    return any(name.endswith(ext) for ext in IMAGE_EXTENSIONS)


class ImageSizeLimitMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.method in {"POST", "PUT", "PATCH"} and request.FILES:
            for uploaded in request.FILES.values():
                if uploaded_image_too_large(uploaded):
                    from django.http import JsonResponse
                    return JsonResponse(
                        {"detail": IMAGE_SIZE_MESSAGE, "code": "image_size"},
                        status=400,
                    )
        return self.get_response(request)


def scrub_stored_file(page_content, url, name):
    """Clear a deleted cloud file everywhere the page still points at it."""
    if not isinstance(page_content, dict):
        return False
    changed = False

    def matches(value):
        if not isinstance(value, str) or not value:
            return False
        if url and value == url:
            return True
        return bool(name and name in value)

    def walk(node):
        nonlocal changed
        if isinstance(node, dict):
            for key, value in list(node.items()):
                if matches(value):
                    node[key] = None
                    changed = True
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(page_content)
    return changed


def sync_video_url(page_content, url):
    """Point every video section at the club's one video file."""
    if not isinstance(page_content, dict):
        return False
    sections = page_content.get("sections") or {}
    if not isinstance(sections, dict):
        return False
    changed = False
    for section in sections.values():
        if isinstance(section, dict) and section.get("type") == "video":
            if section.get("video_url") != url:
                section["video_url"] = url
                changed = True
    return changed
