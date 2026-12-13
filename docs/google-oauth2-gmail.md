# Gmail notifications with Google OAuth2 / XOAUTH2

The email re-authentication notification can use Gmail SMTP with **Google OAuth2 / XOAUTH2** instead of an SMTP password, Gmail app password, or regular Google password. OAuth authentication uses Google's `https://mail.google.com/` scope.

SMTP-password authentication remains available for SMTP providers that use a password or provider-issued token. It is not recommended for Gmail.

## Google Cloud setup

1. Create or select a Google Cloud project.
2. Enable the Gmail API.
3. Configure the Google OAuth consent screen.
   - Add the `https://mail.google.com/` scope.
   - Add the Google account that will send notifications as a test user while the project is in testing.
   - Google classifies this scope as restricted. A production app may require Google verification and may need to meet Google's security and privacy requirements.
4. Create an OAuth client of type **Web application**.
5. Add this **Authorized redirect URI**, replacing `<public-base-url>` with this app's externally reachable HTTPS base URL:

   ```text
   <public-base-url>/oauth/google/callback
   ```

   The URI must exactly match the **Public base URL** in app settings plus `/oauth/google/callback`.
6. Copy the OAuth client ID and client secret.

## App setup

1. Open **Settings → Email notifications**.
2. Choose **Google OAuth2 / XOAUTH2** for **SMTP authentication**.
3. Enter the Google OAuth2 client ID and client secret.
4. Set **SMTP host** to `smtp.gmail.com`, **SMTP port** to `587`, and enable **Use STARTTLS**. These are set automatically after Google sign-in.
5. Save settings.
6. Choose **Sign in with Google**, select the Gmail account, and grant the requested access.
7. Confirm **Connected with Google** appears. The app sets SMTP username, From email, and notification recipient if they are not already configured.
8. **From email**, when set, must match the authorized Google account or an address that account is allowed to send as.

The app stores the OAuth client secret and Google refresh token in the mounted data directory. Treat backups and the data volume as sensitive. The app requests offline access so it can refresh short-lived Google access tokens for scheduled notifications. If Google revokes access or the refresh token expires, choose **Sign in with Google** again.

## Environment variables

Settings saved in the app take precedence over environment variables. The following environment variables provide defaults or headless configuration:

- `SMTP_AUTH_METHOD=oauth2`
- `SMTP_HOST=smtp.gmail.com`
- `SMTP_PORT=587`
- `SMTP_USERNAME=<gmail-address>`
- `SMTP_FROM=<gmail-address>`
- `SMTP_USE_TLS=true`
- `NOTIFICATION_EMAIL=<recipient-address>`
- `GOOGLE_OAUTH_CLIENT_ID`
- `GOOGLE_OAUTH_CLIENT_SECRET`
- `GOOGLE_OAUTH_REFRESH_TOKEN`
- `GOOGLE_OAUTH_EMAIL=<gmail-address>`

A refresh token obtained with offline access and the `https://mail.google.com/` scope is required. **Sign in with Google** in app settings is the supported way to obtain and save it.
