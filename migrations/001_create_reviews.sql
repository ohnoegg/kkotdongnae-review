begin;

-- Keep the generated review identifiers and the five-column export order.
create table public.reviews (
    id bigint primary key,
    rating smallint not null,
    keywords jsonb not null,
    content text not null,
    visit_context jsonb not null,

    -- Exported review identifiers are positive, ratings are bounded, and reviews have text.
    constraint reviews_id_positive check (id > 0),
    constraint reviews_rating_range check (rating between 1 and 5),
    constraint reviews_content_nonblank check (content ~ '[^[:space:]]'),

    -- Reviews may omit tags by using an empty array. Every supplied tag belongs to the review vocabulary.
    constraint reviews_keywords_valid check (
        jsonb_typeof(keywords) = 'array'
        and keywords <@ '[
            "꽃이 싱싱해요", "꽃이 오래가요", "꽃 상태가 좋아요",
            "꽃 조합이 예뻐요", "색감이 예뻐요", "디자인이 감각적이에요", "요청한 스타일과 잘 맞아요",
            "가격이 합리적이에요", "가격 대비 풍성해요",
            "꽃 종류가 다양해요", "특별한 꽃이 있어요",
            "원하는 대로 제작해줘요", "추천을 잘해줘요",
            "친절해요", "상담이 자세해요", "제작이 빨라요",
            "포장이 정성스러워요", "배송이 정확해요", "상품을 안전하게 전달해요"
        ]'::jsonb
    ),

    -- Retain the exported object's key names and reject missing, null, or unsupported context values.
    constraint reviews_visit_context_valid check ((
        jsonb_typeof(visit_context) = 'object'
        and visit_context ->> 'purpose' in (
            'BIRTHDAY', 'ANNIVERSARY', 'GRADUATION_OR_ADMISSION', 'GRATITUDE',
            'CONGRATULATIONS_OR_ENCOURAGEMENT', 'CONFESSION_OR_PROPOSAL', 'COMFORT_OR_MEMORIAL',
            'HOUSEWARMING_OR_BUSINESS_OPENING', 'DECOR_OR_PERSONAL_COLLECTION', 'OTHER'
        )
        and visit_context ->> 'recipient' in (
            'SELF', 'PARTNER', 'PARENTS', 'FAMILY_OR_RELATIVE', 'FRIEND_OR_ACQUAINTANCE',
            'TEACHER_OR_COWORKER', 'CLIENT_OR_ORGANIZATION', 'OTHER'
        )
        and visit_context ->> 'productType' in (
            'BOUQUET', 'FLOWER_BASKET', 'VASE_ARRANGEMENT', 'POTTED_PLANT', 'WREATH', 'OTHER'
        )
        and visit_context ->> 'orderMethod' in ('WALK_IN', 'RESERVATION')
        and visit_context ->> 'fulfillmentMethod' in ('PICKUP', 'DELIVERY')
        and jsonb_typeof(visit_context -> 'customMade') = 'boolean'
    ) is true)
);

-- Support taking the next page by review identifier within a selected star rating.
create index reviews_rating_id_idx on public.reviews (rating, id desc);

commit;
