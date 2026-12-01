\set ON_ERROR_STOP on

begin;

-- Run with psql from the repository root. Preserve review identifiers and map visitContext to visit_context.
\copy public.reviews (id, rating, keywords, content, visit_context) from 'review.csv' with (format csv, header true, encoding 'UTF8')

commit;
