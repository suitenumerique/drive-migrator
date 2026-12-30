# Documenting a connector

Every connector of this repository has a page in this folder. It comes in the
same pull request as the code, and changes with it.

## Who reads it

- **The operator** who enables the connector on an instance. They must succeed
  with this page alone, without reading the code.
- **The administration** that decides whether to migrate. They look for what
  is migrated, what is lost and who gets access.
- **The next maintainer**, who needs the quirks of the platform.

## How to write it

1. Copy [TEMPLATE.md](./TEMPLATE.md) to `<platform>.md`. One page per platform,
   even when it is both a source and a destination.
2. Fill every section. If one does not apply, write "None" and why in a few
   words: an empty section reads as an oversight.
3. Add the platform to the tables of the [connector list](./README.md).
4. Follow your own page on a clean local setup before asking for a review.

## Rules

- **Write what you checked.** If you could not test a case, say so.
- **Be clear about losses and access.** A file left behind or a member who
  becomes owner matters more than a feature.
- **Describe the connector, not one instance.** Use example addresses, and no
  value from a production instance.
- **No secret and no personal data**, in the text or in screenshots.
- **Document every setting**, with its default.
- **Write in English**, in short sentences, with the exact names of variables.

## When to update it

In the same pull request as a change to a setting, a requirement, what is
migrated, or the access given to members.

A connector kept in your own package can use the same template, in your own
repository.

## Good examples

[La Suite Drive](./drive.md) for a destination, and
[Local folder](./filesystem.md) for a very small source.
