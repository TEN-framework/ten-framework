# Spatius Avatar for TEN

This extension streams TEN audio to Spatius and publishes avatar output to an
Agora channel. Existing graphs use Prism (V2) by default. To use Spectrum (V3),
set `model` to `"spectrum"` in the avatar node's `property.params` and provide
the `spatius_avatar_id` for your Spectrum avatar.

Both models use the existing Agora credentials. Spectrum requires a numeric
`agora_uid` from 1 through 4294967295 and an Agora token that authorizes that
UID in the target channel. The extension can also generate the token from the
configured Agora app certificate.
