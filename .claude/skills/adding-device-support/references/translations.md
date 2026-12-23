# Names and labels

Descriptors carry no names. Text comes from `translations/<language>.json`, found by `translation_key`, which defaults to the descriptor's `key`. `tests/test_translations.py` fails on a missing entry in any language.

- **Fill in every language** with a real translation in the same change. Reuse the wording that file already has for the same thing.
- **English names** are in sentence case: "Filter status". Capitalize only proper nouns and Samsung feature names.
- **Set `translation_key`** only to share an entry or point to a differently named one. Two descriptors with the same key on one platform already share one: right for an OCF and vendor pair, wrong for two different things.
- **Prefer a `device_class`** that already gives translated states over writing your own.

## Codes as options

Options are the raw device codes. Labels go under `entity.select.<translation_key>.state.<code>`, with the code in lower case. An unlabeled code is shown raw, which is better than a guessed label. Course codes mean different things in different course tables, so label them under the right table's key.

## Text built in Python

Anything Python puts in front of the user needs a catalog entry too:

- **Instance names** (`use_instance_name`) need `selector.instance_name.options.<slug>`. Write what a person calls the part, not the href: `door_cvroom` is "Flex zone door". Read it inside each template it fills. It is a capitalized noun phrase without an article, and templates start with `{instance_name}` in every language. Where an adjective must agree with it, choose names of one gender or add a separator.
- **Other placeholders** need an entry if they are words. Numbers and hrefs don't.
- **Fallback labels** from a `display_fn` that produce English are missing entries. Names the device itself supplies are fine as they are.
