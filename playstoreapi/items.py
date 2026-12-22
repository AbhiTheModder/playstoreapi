"""App details via the `/fdfe/getItems` endpoint.

POST `/fdfe/getItems` takes a raw `ItemRequest` body and answers raw
`ItemResponse` bytes with no `ResponseWrapper` envelope. Every request
is signed with the `X-PS-RH` gzip-proto header built from the session's
device identity, carries a device-derived Dalvik User-Agent, and asks
for a subset of the response through `x-dfe-item-field-mask`.

The `ItemResponse` is mapped back onto the library's `Item` protobuf -
the same message shape search() returns - so details()/bulkDetails()
keep the library's uniform dictionary format.
"""

import base64
import gzip
import time
import uuid

from . import googleplay_pb2

URL_GET_ITEMS = "https://android.clients.google.com/fdfe/getItems"

DEFAULT_ANDROID_SDK = 34
DEFAULT_VENDING_VERSION_CODE = 82201710

# ItemResponse.Item.RegionalMetadata field numbers Play is known to send.
REGIONAL_FIELDS_ALL = (
    1, 2, 6, 7, 8, 9, 10, 11, 12, 14, 15, 17, 18, 19, 21, 25, 26, 27, 28,
    29, 30, 31, 32, 33, 34, 38, 40, 41,
)

# ItemResponse.Item.GenericMetadata field numbers Play is known to send.
# A bit for a field Play does not send is not harmless: with 121 set,
# getItems answers HTTP 200 with no item at all, for every package.
GENERIC_FIELDS_ALL = (
    1, 2, 3, 4, 8, 9, 10, 11, 12, 13, 14, 15, 16, 20, 22, 23, 24, 25, 26,
    27, 28, 29, 30, 31, 32, 34, 36, 37, 40, 41, 42, 43, 44, 45, 47, 48,
    55, 56, 58, 59, 60, 61, 62, 63, 64, 66, 67, 68, 70, 72, 73, 75, 76,
    77, 79, 81, 82, 83, 84, 86, 88, 90, 91, 92, 95, 97, 100, 103, 105,
    111, 112, 116,
)

IMAGE_TYPE_ICON = 1
IMAGE_TYPE_SCREENSHOT = 4

CONTENT_TYPE_PROTO = "application/x-protobuf"


def _gzip_b64(data):
    """gzip then URL-safe base64 without padding."""
    return (
        base64.urlsafe_b64encode(gzip.compress(data, mtime=0))
        .decode("ascii")
        .rstrip("=")
    )


def _bitset_bytes(field_numbers):
    """Java BitSet.toByteArray(): little-endian bytes, LSB-first bits."""
    numbers = tuple(field_numbers)
    if not numbers:
        return b""
    out = bytearray(max(numbers) // 8 + 1)
    for number in numbers:
        out[number // 8] |= 1 << (number % 8)
    return bytes(out)


def item_field_mask(
    regional=REGIONAL_FIELDS_ALL, generic=GENERIC_FIELDS_ALL
):
    """Standard-alphabet unpadded base64 of the FieldMask proto.

    A URL-safe encoding answers HTTP 500 DF-DFERH-01; the shared bitset
    rides field 3 and the type-specific one field 4.
    """
    mask = googleplay_pb2.FieldMask()
    shared = _bitset_bytes(regional)
    type_specific = _bitset_bytes(generic)
    if shared:
        mask.shared_fields = shared
    if type_specific:
        mask.type_specific_fields = type_specific
    return base64.b64encode(mask.SerializeToString()).decode("ascii").rstrip("=")


def dalvik_user_agent(device_properties):
    """The Dalvik string every anonymous request (getItems, delivery) sends."""
    return "Dalvik/2.1.0 (Linux; U; Android {sdk}; {brand} {model} Build/{build_id})".format(
        sdk=device_properties.get("build.version.sdk_int"),
        brand=device_properties.get("build.brand"),
        model=device_properties.get("build.model"),
        build_id=device_properties.get("build.id"),
    )


def _timestamp(millis):
    timestamp = googleplay_pb2.Timestamp()
    timestamp.seconds = millis // 1000
    timestamp.nanos = (millis % 1000) * 1_000_000
    return timestamp


def ps_rh_header(device_properties, gsf_id, locale):
    """The `X-PS-RH` header: gzip+base64 of the RequestHeader proto.

    Returns None when there is no gsfId to sign with.
    """
    if gsf_id is None:
        return None

    def prop(key, default=""):
        value = device_properties.get(key)
        return value if value not in (None, "") else default

    now_ms = int(time.time() * 1000)
    timestamp = _timestamp(now_ms)

    container = googleplay_pb2.TimestampContainer()
    nested = container.nested_timestamp
    nested.wrapper.timestamp.CopyFrom(timestamp)
    nested.timestamp.CopyFrom(timestamp)

    country = locale.rsplit("_", 1)[-1] if "_" in locale else ""
    locality = googleplay_pb2.Locality()
    locality.unknown1 = 1
    locality.unknown2 = 2
    locality.countryCode = ""
    locality.region.entry = country
    locality.region.timestamp.CopyFrom(timestamp)
    locality.country.entry = country
    locality.country.timestamp.CopyFrom(timestamp)
    locality.unknown3 = 0

    header = googleplay_pb2.RequestHeader()
    header.encodedTimestamps.data = _gzip_b64(container.SerializeToString())
    header.locality.encodedLocalityProto = _gzip_b64(locality.SerializeToString())
    header.unknown.integer = 5
    header.empty = ""
    android = header.deviceMeta.android
    android.androidSdk = int(
        prop("build.version.sdk_int", DEFAULT_ANDROID_SDK) or DEFAULT_ANDROID_SDK
    )
    android.buildNumber = prop("build.id")
    android.androidVersion = prop("build.version.release")
    android.unknown = int(
        prop("vending.versioncode")
        or prop("vending.version", DEFAULT_VENDING_VERSION_CODE)
        or DEFAULT_VENDING_VERSION_CODE
    )
    header.deviceMeta.unknown1.SetInParent()
    header.deviceMeta.unknown2 = 1
    user_agent = header.userAgent
    user_agent.deviceName = prop("build.device")
    user_agent.deviceHardware = prop("build.hardware")
    user_agent.deviceModelName = prop("build.model")
    user_agent.finskyVersion = "Finsky/{}".format(prop("vending.versionstring"))
    user_agent.deviceProductName = prop("build.product")
    user_agent.androidId = gsf_id
    user_agent.buildFingerprint = prop("build.fingerprint")
    header.uuid.uuid = str(uuid.uuid4())
    header.uuid.unknown = 2

    return _gzip_b64(header.SerializeToString())


def get_items_headers(api, field_mask=None):
    """Request headers for getItems, plus the auth bearer token."""
    locale_tag = api.deviceBuilder.locale.replace("_", "-")
    headers = {
        "User-Agent": dalvik_user_agent(api.deviceBuilder.device),
        "accept-language": locale_tag,
        "x-dfe-userlanguages": locale_tag,
        "x-ps-rh": ps_rh_header(
            api.deviceBuilder.device, api.gsfId, api.deviceBuilder.locale
        ),
        "x-dfe-item-field-mask": field_mask or item_field_mask(),
        "Content-Type": CONTENT_TYPE_PROTO,
    }
    if headers["x-ps-rh"] is None:
        raise ValueError("getItems needs a gsfId to sign its X-PS-RH header")
    if api.authSubToken is not None:
        headers["Authorization"] = "Bearer %s" % api.authSubToken
    return headers


def fetch_items(api, package_names):
    """POST the ItemRequest and return the parsed ItemResponse.

    Play answers one Item per requested package; a package it has nothing
    for is absent rather than empty, so match on package name.
    """
    request = googleplay_pb2.ItemRequest()
    for package_name in package_names:
        request.items.add().info.identifier.id = package_name

    if api.delay:
        tosleep = -(time.time() - api.lastRequest - api.delay)
        if tosleep > 0:
            time.sleep(tosleep)

    response = api.session.post(
        URL_GET_ITEMS,
        data=request.SerializeToString(),
        headers=get_items_headers(api),
        verify=api.ssl_verify,
        timeout=60,
        proxies=api.proxies_config,
    )
    api.lastRequest = time.time()
    response.raise_for_status()
    return googleplay_pb2.ItemResponse.FromString(response.content)


def _developer_name(generic):
    """In the EEA, developer_name carries the merchant of record."""
    return (
        generic.developer_tag.name
        or generic.developer_name.data
        or generic.developer_info.metadata.name
    )


def to_library_item(item):
    """Map an ItemResponse.Item onto the library's Item protobuf.

    details()/bulkDetails() consumers get the same dictionary shape
    search() returns. Fields getItems does not carry (categoryId,
    availability, annotations, appInfo, the file list) stay unset;
    downloads keep using the delivery endpoint.
    """
    metadata = item.metadata
    package_name = metadata.package_name.data
    if not package_name:
        return None

    regional = metadata.regional_metadata
    generic = metadata.generic_metadata
    version_info = generic.version_info

    out = googleplay_pb2.Item()
    out.id = package_name
    title = regional.app_name.data
    if title:
        out.title = title
    developer_name = _developer_name(generic)
    if developer_name:
        out.creator = developer_name
    if regional.description.data:
        out.descriptionHtml = regional.description.data
    if regional.share.target.play_store.url:
        out.shareUrl = regional.share.target.play_store.url
    if generic.tagline.data:
        out.subtitle = generic.tagline.data
    if generic.promotional_description.data:
        out.promotionalDescription = generic.promotional_description.data

    rating = regional.rating
    if regional.HasField("rating"):
        aggregate = out.aggregateRating
        aggregate.starRating = rating.star_rating
        aggregate.ratingsCount = rating.rating_count
        aggregate.oneStarRatings = rating.rating_one_star
        aggregate.twoStarRatings = rating.rating_two_star
        aggregate.threeStarRatings = rating.rating_three_star
        aggregate.fourStarRatings = rating.rating_four_star
        aggregate.fiveStarRatings = rating.rating_five_star
        if rating.rating_label:
            aggregate.ratingLabel = rating.rating_label
        if rating.rating_count_label_abbreviated:
            aggregate.ratingCountLabelAbbreviated = (
                rating.rating_count_label_abbreviated
            )
        if rating.rating_count_label:
            aggregate.ratingCountLabel = rating.rating_count_label

    offers = regional.price.offer_wrapper.offer
    if offers:
        offer = offers[0]
        mapped = out.offer.add()
        mapped.micros = offer.amount.money.micros
        if offer.amount.money.formatted_amount:
            mapped.formattedAmount = offer.amount.money.formatted_amount
        mapped.checkoutFlowRequired = offer.checkout_required
        mapped.offerType = version_info.offer_type or 1

    if regional.HasField("content_rating") and regional.content_rating.title:
        content_rating = regional.content_rating
        mapped = out.contentRating
        mapped.title = content_rating.title
        if content_rating.recommendation_and_description_html:
            mapped.recommendationAndDescriptionHtml = (
                content_rating.recommendation_and_description_html
            )
        if content_rating.HasField("image") and content_rating.image.metadata.url:
            mapped.contentRatingImage.image.url = (
                content_rating.image.metadata.url
            )
            mapped.contentRatingImage.dimension.width = (
                content_rating.image.dimensions.width
            )
            mapped.contentRatingImage.dimension.height = (
                content_rating.image.dimensions.height
            )

    if regional.HasField("icon") and regional.icon.metadata:
        entry = regional.icon.metadata[0]
        image = out.image.add()
        image.imageType = IMAGE_TYPE_ICON
        if entry.metadata.url:
            image.imageUrl = entry.metadata.url
        image.dimension.width = entry.dimensions.width
        image.dimension.height = entry.dimensions.height
    for entry in generic.images.metadata:
        image = out.image.add()
        image.imageType = IMAGE_TYPE_SCREENSHOT
        if entry.metadata.url:
            image.imageUrl = entry.metadata.url
        image.dimension.width = entry.dimensions.width
        image.dimension.height = entry.dimensions.height

    app_details = out.details.appDetails
    if title:
        app_details.title = title
    if developer_name:
        app_details.developerName = developer_name
    if version_info.version_code:
        app_details.versionCode = version_info.version_code
    if version_info.version_string:
        app_details.versionString = version_info.version_string
    app_details.packageName = package_name
    if generic.developer_info.email:
        app_details.developerEmail = generic.developer_info.email
    if generic.developer_info.website:
        app_details.developerWebsite = generic.developer_info.website
    # AppDetails.developerAddress carries <br/>-separated address lines.
    if generic.developer_info.metadata.address:
        app_details.developerAddress = generic.developer_info.metadata.address.replace(
            "\n", "<br/>"
        )
    if generic.update_info.changelog:
        app_details.recentChangesHtml = generic.update_info.changelog
    if generic.update_info.last_updated:
        app_details.infoUpdatedOn = generic.update_info.last_updated
    for permission in generic.permission_wrapper.permissions:
        if permission.data:
            app_details.permission.append(permission.data)
    if generic.apk_metadata_wrapper.total_size:
        app_details.infoDownloadSize = generic.apk_metadata_wrapper.total_size
    if regional.category.name:
        app_details.categoryName = regional.category.name
    if generic.dependencies.target_sdk:
        app_details.targetSdkVersion = generic.dependencies.target_sdk
    if generic.dependencies.install_location:
        app_details.installLocation = generic.dependencies.install_location
    if generic.in_app_purchases.price_range:
        app_details.inAppProduct = generic.in_app_purchases.price_range
    downloads = generic.downloads
    if downloads.count_exact or downloads.count_rounded:
        app_details.downloadCount = (
            downloads.count_exact or downloads.count_rounded
        )
        if downloads.label_long:
            app_details.downloadLabelDisplay = downloads.label_long
        if downloads.label_abbreviated:
            app_details.downloadLabelAbbreviated = downloads.label_abbreviated
        if downloads.label_short:
            app_details.downloadLabel = downloads.label_short
    for certificate_set in generic.certificate_wrapper.certificate_set:
        mapped = app_details.certificateSet.add()
        if certificate_set.sha1:
            mapped.certificateHash.append(certificate_set.sha1)
        if certificate_set.sha256:
            mapped.sha256.append(certificate_set.sha256)
    developer_metadata = generic.developer_info.metadata
    if (
        developer_metadata.name
        or developer_metadata.support_email
        or developer_metadata.phone
    ):
        support = app_details.support
        if developer_metadata.name:
            support.developerName = developer_metadata.name
        if developer_metadata.support_email:
            support.developerEmail = developer_metadata.support_email
        if developer_metadata.address:
            support.developerAddress = developer_metadata.address.replace(
                "\n", "<br/>"
            )
        if developer_metadata.phone:
            support.developerPhoneNumber = developer_metadata.phone
    if generic.HasField("compatibility"):
        for device in generic.compatibility.device:
            mapped = app_details.compatibility.activeDevices.add()
            if device.required_os:
                mapped.requiredOS = device.required_os
            if device.name:
                mapped.name = device.name
    launch_info = generic.launch_info
    if launch_info.launch_date or launch_info.timestamp.seconds:
        if launch_info.launch_date:
            app_details.appLaunch.date = launch_info.launch_date
        app_details.appLaunch.time.timestamp = (
            launch_info.timestamp.seconds * 1000
            + launch_info.timestamp.nanos // 1_000_000
        )

    return out


def get_item_documents(api, package_names):
    """Fetch details for several packages, returning {package: Item}.

    A package Play has nothing for is absent from the result rather
    than empty.
    """
    if not package_names:
        return {}
    response = fetch_items(api, package_names)
    documents = {}
    for item in response.item:
        mapped = to_library_item(item)
        if mapped is not None and mapped.id:
            documents[mapped.id] = mapped
    return documents
