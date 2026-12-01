# 리뷰 데모 데이터 생성 지침

이 저장소에서 리뷰 데모 데이터 생성 요청을 받으면, 리뷰 한 건을 한 행으로 만들어 `review.csv`에 추가한다. 기존 헤더, 열 순서, 리뷰 행을 보존하고 아래에 기입된 작성 규칙을 적용한다.

`review.csv`의 열 순서는 `id`, `rating`, `keywords`, `content`, `visitContext`다.

## 리뷰 묶음 실행

사용자가 리뷰 묶음 생성이나 이어쓰기를 요청하면 [리뷰 묶음 작성 스킬](skills/review-batch-writer/SKILL.md)의 실행 절차를 읽고 Codex가 해당 스크립트를 시작한다. 작성 스크립트가 순번, 별점, 구매 상황과 키워드를 배정하고, 별도의 작성용 Codex가 본문을 직접 쓴다.

## 필드별 작성 규칙

### `id`
int type

### `rating`
평점은 1부터 5까지의 랜덤한 정수다.

<!-- 작성 규칙 입력 -->

### `keywords`

사용자가 선택한 키워드의 문자열 배열이다. 파일에 쓸 때 배열을 JSON (JavaScript Object Notation) 형식의 텍스트로 변환해 한 셀에 저장한다.

리뷰의 구매 및 이용 경험에 해당하는 태그를 아래 목록에서 선택한다. 여러 카테고리에서 복수 선택할 수 있다. 태그 문구를 표에 적힌 그대로 사용하고, 같은 태그는 배열에 한 번만 넣는다.

| 카테고리 | 평가 태그 |
| --- | --- |
| 꽃 품질 | 꽃이 싱싱해요, 꽃이 오래가요, 꽃 상태가 좋아요 |
| 디자인 | 꽃 조합이 예뻐요, 색감이 예뻐요, 디자인이 감각적이에요, 요청한 스타일과 잘 맞아요 |
| 가격 | 가격이 합리적이에요, 가격 대비 풍성해요 |
| 상품 다양성 | 꽃 종류가 다양해요, 특별한 꽃이 있어요 |
| 맞춤 제작 | 원하는 대로 제작해줘요, 추천을 잘해줘요 |
| 서비스 | 친절해요, 상담이 자세해요, 제작이 빨라요 |
| 포장·배송 | 포장이 정성스러워요, 배송이 정확해요, 상품을 안전하게 전달해요 |

### `content`

- 고객이 직접 겪은 구매 경험을 일상적인 한국어로 쓴다. 핵심 경험을 중심으로 쓰고, 리뷰마다 문장 길이와 말투를 자연스럽게 바꾼다.
- `rating`에 맞춰 전체 어조를 정한다. 4~5점은 만족한 점을 중심으로, 3점은 무난했던 경험이나 좋았던 점과 아쉬웠던 점을 함께, 1~2점은 구체적으로 아쉬웠던 점을 중심으로 쓴다.
- 구매 목적, 선물 대상, 상품, 주문·수령 방식, 맞춤 제작 여부는 `visitContext`와 일치하게 쓴다. 본문에는 경험을 이해하는 데 필요한 맥락만 담는다.
- `keywords`에서 선택한 태그 중 본문에 필요한 것만 고객의 표현으로 풀어 쓴다. 꽃 조합이 마음에 들었다면 어떤 색이 잘 어울렸는지처럼 경험한 내용에 녹인다.

### `visitContext`

방문 맥락을 담는 객체다. 파일에 쓸 때 객체를 JSON (JavaScript Object Notation) 형식의 텍스트로 변환해 한 셀에 저장한다.

꽃을 구매한 목적과 꽃을 받을 대상을 기록한다. `purpose`, `recipient`, `productType`, `orderMethod`, `fulfillmentMethod`에는 표의 저장값 중 하나씩 넣고, `customMade`에는 불리언 값을 넣는다. 여섯 키는 모두 `visitContext`에 직접 둔다.

연결된 주문 데이터에서 확인할 수 있는 값은 해당 주문에서 가져온다. 주문 데이터가 없으면 데모 리뷰의 구매 상황에 맞춰 값을 선택한다.

#### 구매 목적 `purpose`

꽃을 구매한 주된 목적을 하나 선택한다.

| 구매 목적 | 저장값 |
| --- | --- |
| 생일 | `BIRTHDAY` |
| 기념일 | `ANNIVERSARY` |
| 졸업·입학 | `GRADUATION_OR_ADMISSION` |
| 감사 | `GRATITUDE` |
| 축하·응원 | `CONGRATULATIONS_OR_ENCOURAGEMENT` |
| 고백·프로포즈 | `CONFESSION_OR_PROPOSAL` |
| 위로·추모 | `COMFORT_OR_MEMORIAL` |
| 집들이·개업 | `HOUSEWARMING_OR_BUSINESS_OPENING` |
| 인테리어·개인 소장 | `DECOR_OR_PERSONAL_COLLECTION` |
| 기타 | `OTHER` |

#### 선물 대상 `recipient`

꽃을 받을 대상과 구매자의 관계를 기록한다. 본인용 구매에는 `SELF`를 사용한다.

| 선물 대상 | 저장값 |
| --- | --- |
| 나 자신 | `SELF` |
| 연인·배우자 | `PARTNER` |
| 부모님 | `PARENTS` |
| 가족·친척 | `FAMILY_OR_RELATIVE` |
| 친구·지인 | `FRIEND_OR_ACQUAINTANCE` |
| 선생님·직장 동료 | `TEACHER_OR_COWORKER` |
| 거래처·단체 | `CLIENT_OR_ORGANIZATION` |
| 기타 | `OTHER` |

#### 구매 상품 유형 `productType`

| 상품 유형 | 저장값 | 설명 |
| --- | --- | --- |
| 꽃다발 | `BOUQUET` | 일반 꽃다발, 미니 꽃다발 |
| 꽃바구니 | `FLOWER_BASKET` | 바구니 형태의 꽃 상품 |
| 화병 꽃꽂이 | `VASE_ARRANGEMENT` | 화병에 구성된 꽃 |
| 화분·식물 | `POTTED_PLANT` | 관엽식물, 개업 화분 등 |
| 화환 | `WREATH` | 축하·근조 화환 |
| 기타 | `OTHER` | 그 외 제작 상품 |

#### 주문·수령 방식

| 키 | 저장값 |
| --- | --- |
| `orderMethod` | `WALK_IN`은 즉석 구매, `RESERVATION`은 사전 예약 |
| `fulfillmentMethod` | `PICKUP`은 매장 직접 수령, `DELIVERY`는 배송 |
| `customMade` | 맞춤 제작이면 `true`, 그 외에는 `false` |
