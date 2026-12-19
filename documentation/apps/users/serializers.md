# users serializers

This page records serializer classes defined in `src/users/serializers.py` and the API code that actually wires them. A serializer's presence in the module does not, by itself, mean an endpoint exposes it.

## CreateUserSerializer

Creates an inactive `User`. `username` is required; at least one of `email` or `phone_number` must be supplied. The three fields are write-only. Creation calls `User.full_clean()` before saving. Account activation remains in `auth_users`, not in this serializer.

## GetUserSerializer

Read-only account representation returned by `UserAPIView.get()`. It exposes account identity/contact, theme/language/color/birthdate, email/phone verification flags, staff/superuser flags and the derived `has_password` boolean. It never exposes password material.

## UpdateUserSerializer

Updates username, birthdate, theme and color. The class declares email and phone fields but rejects either field during validation: contact changes must use the verified contact-change workflow in `users.contact_api`. Theme and color are user presentation preferences, not deployment/runtime policy.

## Password serializers

- `SetPasswordSerializer` accepts write-only `new_password` and `new_confirm_password`, requires equality and Django password validation, and refuses to overwrite an existing usable password.
- `ChangePasswordSerializer` receives the current user at initialization, validates the current password and the new password/confirmation, then calls `set_password()`.
- `RemovePasswordSerializer` receives the current user, validates the current password and requires that a usable password already exists; save sets an unusable password. This is the serializer wired to `POST /remove-password/`.
- `DeletePasswordSerializer` is also defined in `src/users/serializers.py`. It accepts write-only `password` and `confirm_password`, compares them and checks the supplied user's current password; its save method assigns an empty string to the password field. However, the current `users.apis` imports and the `users.api_urls` route table do not use this class. It is an orphaned source definition, not an active API contract. Do not confuse it with the active `RemovePasswordSerializer` endpoint.

## Profile serializers

- `AddImageProfileSerializer` accepts a write-only image and order, constructs a `Profile` for the user passed by the view, runs model validation and saves it.
- `OrderImageProfileSerializer` accepts a write-only JSON object mapping profile IDs to integer positions. It rejects non-digit keys, non-integer positions and non-object input; IDs not owned by the current user are ignored by its save implementation.
- `ProfileImagerSerializer` is the active read serializer used by `ProfileViewSet.list()`. It returns `id`, `order` and a read-only `image_url`. The URL is returned from the stored image field as a relative URL; missing or inaccessible image URLs return `null`.
- Profile deletion is performed by `ProfileViewSet.delete()` after the view scopes the lookup to `request.user`; it does not use a delete serializer.

## Sensitivity and permission

Serializers do not replace authorization. The user and profile API views require the session/JWT authentication class and authenticated access; profile list/mutation operations are scoped to `request.user`. Contact mutations are kept behind the OTP-verified contact-change API. The unreferenced `DeletePasswordSerializer` must not be treated as evidence of a separate public endpoint.

## API -> serializer -> model

| API/view operation | Serializer or implementation | Effect |
|---|---|---|
| `GET /user/` | `GetUserSerializer` | Read current account representation |
| `PUT /user/` | `UpdateUserSerializer` | Update allowed account preferences/profile fields |
| `POST /set-password/` | `SetPasswordSerializer` | Set a password only when none is usable |
| `POST /change-password/` | `ChangePasswordSerializer` | Verify current password and change it |
| `POST /remove-password/` | `RemovePasswordSerializer` | Mark the current password unusable |
| Profile list | `ProfileImagerSerializer` | Return current user's profile image rows |
| Profile set/order | `AddImageProfileSerializer` / `OrderImageProfileSerializer` | Validate and persist profile image/order data |
| Profile delete | view-level ownership lookup | Delete only a profile belonging to the current user |

Source of truth: `src/users/serializers.py`, `src/users/apis.py`, `src/users/api_urls.py` and `src/users/contact_api.py`.
