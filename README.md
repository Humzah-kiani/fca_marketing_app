# FCA-Compliant Marketing Generator

The app includes a direct social publisher in the **Publish** workspace. It uses official Meta and LinkedIn APIs and does not use Buffer, Publer, or Ayrshare.

## Included
- Instagram, Facebook Pages, and LinkedIn
- Image/video posts, Reels, supported carousels, and Stories where the platform API supports them
- Account connection through Meta and LinkedIn OAuth; access tokens are encrypted at rest
- Immediate or scheduled publishing, with a timestamped queue and explicit publish confirmation
- History posts can be sent to the publisher composer with their text prefilled; media selection and confirmation remain required
- Optional links to finish composing on each platform's own site; media must be attached there manually

## Setup

```bash
pip install -r requirements.txt
```

Configure these values in `.streamlit/secrets.toml` or the deployment's secret manager. Never commit secrets:

```toml
OAUTH_REDIRECT_URI = "https://your-deployed-app.example"
APP_ENCRYPTION_KEY = "paste-generated-value-here"
CLOUDINARY_CLOUD_NAME = "your-cloud-name"
CLOUDINARY_API_KEY = "your-cloudinary-api-key"
CLOUDINARY_API_SECRET = "your-cloudinary-api-secret"
```

Generate the encryption key with:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

The app is already wired to `direct_social_publisher.py`; authenticated users open **Publish** in the workspace navigation. The publisher uses one shared set of connected accounts, media library, and publishing queue for all app users. Every signed-in user can publish through the connected Instagram, Facebook Page, and LinkedIn accounts, so connect only accounts intended for shared use. Configure the OAuth redirect URI, OAuth app credentials, and encryption key in deployment secrets. Register the exact redirect URI in each developer app. Access tokens are encrypted in the publisher database. Meta connects Facebook Pages and their linked Instagram Professional accounts; LinkedIn connects a member account.

Legacy single-account access tokens are supported as an optional fallback. Platform API versions can be configured with `META_GRAPH_VERSION` and `LINKEDIN_VERSION`. `SCHEDULER_DB` can point to a persistent SQLite path; the default is `social_queue.db`.

## Media and publishing

In **Publish → Media library**, upload JPG, PNG, GIF, MP4, MOV, or M4V files (up to 100 MB each). Set `CLOUDINARY_CLOUD_NAME`, `CLOUDINARY_API_KEY`, and `CLOUDINARY_API_SECRET` in deployment secrets to enable uploads. The app saves media to Cloudinary and records it in the shared publisher library; select saved files from **Compose & schedule**. Existing direct public HTTPS URLs are still supported.

Use **Publish** on an active item in **History** to open the publisher with its text prefilled. Posts flagged for compliance review cannot be sent from History; resolve the review first. Choose the destination and media in the publisher, then explicitly confirm before the job is queued.

**Post Tracker** also has a **Publish** action for active posts, routed through the same publisher composer and confirmation flow.

In **Compliance Monitor**, add further FCA guidance pages using this exact format: `**COBS 11 — Records and compliance monitoring** — [https://www.handbook.fca.org.uk/handbook/COBS/11/](https://www.handbook.fca.org.uk/handbook/COBS/11/)`. Use an official FCA HTTPS domain, and enter the same URL as both the Markdown link label and destination. New entries are fetched the next time you run a compliance check.

Cloudinary media URLs are public so Instagram, Facebook, and LinkedIn can retrieve them. Do not upload confidential or client-sensitive files. For hosted deployments, configure `SCHEDULER_DB` to point to persistent storage so the shared saved-media library and scheduled queue survive app restarts. Cloudinary limits the standard upload endpoint to files up to 100 MB; larger files need a separate chunked-upload configuration.

The queue runs in the Streamlit server process while it is running; reliable scheduled publishing requires an always-on server or the module's `--worker` process sharing the same database.

The Compliance Monitor fetches tracked guidance concurrently (up to eight requests at a time), bulk-flags affected generated posts, and shows the change log in pages of 50 entries.

Publishing creates real posts that may not be undoable through the API. Review the content and media before confirming, and route financial promotions through the firm's compliance approval process before publication.

## Platform setup and permissions

### Meta (Instagram + Facebook Pages)
- Create a Meta developer app and add the applicable products/use cases.
- Instagram publishing requires an eligible Instagram professional account and the required permissions/access for the chosen login setup. A personal Instagram account is not sufficient for this publishing flow.
- Facebook publishing requires a Facebook Page and a Page access token with the necessary publishing permissions.
- Common permission areas include `instagram_basic`, `instagram_content_publish`, `pages_show_list`, `pages_read_engagement`, and `pages_manage_posts`; exact requirements vary with the selected Meta login product and app mode.
- App review / business verification may be required before other users or non-role accounts can use the integration.
- Get the actual Instagram professional account ID and Facebook Page ID from the official account/page discovery flow or Meta tools; do not guess them.

### LinkedIn
- Create a LinkedIn developer app and request access to the applicable Share on LinkedIn / Community Management products.
- Use a valid OAuth access token with `w_member_social` for member posting; organization posting requires the appropriate organization permission and the user must have a qualifying Page role.
- `LINKEDIN_AUTHOR_URN` is the author URN, such as `urn:li:person:123` or `urn:li:organization:123`.
- LinkedIn Marketing APIs require a versioned `LinkedIn-Version` header. The version in secrets is a configurable example; use a currently supported version for your app.

Official docs:
- Instagram Platform: https://developers.facebook.com/docs/instagram-platform/
- Meta Graph API: https://developers.facebook.com/docs/graph-api/
- Facebook Pages API: https://developers.facebook.com/docs/pages-api/
- LinkedIn Posts API: https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/posts-api
- LinkedIn Images API: https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/images-api

## Important production notes
- This implementation stores the shared social account tokens encrypted in the publisher database. Protect the encryption key and database, use persistent storage in deployments, and plan for OAuth token expiry/reconnection.
- The in-app scheduler runs only while the Streamlit server process is running. For reliable 24/7 publishing, run the `--worker` process against the same persistent SQLite database.
- Platform APIs can change. Carousel support, image count, file requirements, permissions, app review, and account eligibility are controlled by each platform.
- Meta's carousel media processing can take time. If it is still processing after the polling window, the module reports that rather than publishing an unready container.
- Before using on real accounts, test each platform with a test account/Page and verify the result on the platform itself.
