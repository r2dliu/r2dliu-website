import graphene
from django.utils import timezone
from graphene.types.generic import GenericScalar
from django.core.exceptions import ValidationError
from graphql import GraphQLError

from r2dliu.chinese import browse, drawing, remediation, scheduler, study
from r2dliu.chinese.models import Card, Character, Deck, Review, Word


def get_deck(info, deck_id) -> Deck:
    try:
        return Deck.objects.get(pk=deck_id)
    except (Deck.DoesNotExist, ValidationError):
        raise GraphQLError("Deck not found")


PREVIEW = "preview:"


def preview_card(deck: Deck, hanzi: str) -> Card:
    """The deck's card for hanzi, or an unsaved one if it isn't in the deck."""
    is_word = deck.card_kind == Deck.CardKind.WORD
    subject = (
        Word.objects.filter(simplified=hanzi).first()
        if is_word
        else Character.objects.filter(hanzi=hanzi).first()
    )
    if not subject:
        raise GraphQLError(f"{hanzi} not found")
    field = "word" if is_word else "character"
    existing = deck.cards.filter(**{field: subject}).select_related(
        "deck", "character", "word"
    )
    if existing.exists():
        return existing.get()
    # Not in the deck yet: an unsaved card, just for viewing
    return Card(id=None, deck=deck, state="UPCOMING", **{field: subject})


def get_card(info, card_id, allow_preview=False) -> Card:
    """A card by id. Preview ids (cards not in the deck) only if allowed."""
    if allow_preview and card_id.startswith(PREVIEW):
        deck_id, _, hanzi = card_id[len(PREVIEW) :].partition(":")
        return preview_card(get_deck(info, deck_id), hanzi)
    try:
        return Card.objects.select_related("deck", "character", "word").get(pk=card_id)
    except (Card.DoesNotExist, ValidationError):
        raise GraphQLError("Card not found")


def _humanize(delta) -> str:
    """Anki-style button label: '<1m', '10m', '1h', '3.5d', '2.1mo'."""
    seconds = delta.total_seconds()
    if seconds < 60:
        return "<1m"
    if seconds < 3600:
        return f"{round(seconds / 60)}m"
    if seconds < 86400:
        return f"{round(seconds / 3600)}h"
    if seconds < 30 * 86400:
        return f"{seconds / 86400:.1f}".removesuffix(".0") + "d"
    return f"{seconds / (30 * 86400):.1f}".removesuffix(".0") + "mo"


# ---------------------------------------------------------------------------
# Reference data types
# ---------------------------------------------------------------------------


class CharacterType(graphene.ObjectType):
    id = graphene.ID(required=True)
    hanzi = graphene.String(required=True)
    traditional = graphene.String()
    pinyin = graphene.List(graphene.NonNull(graphene.String), required=True)
    definition = graphene.String(required=True)
    definition_zh = graphene.String(
        required=True, description="Chinese definition; empty if none"
    )
    frequency_rank = graphene.Int()
    written_frequency_rank = graphene.Int()
    hsk_level = graphene.Int()
    stroke_count = graphene.Int(required=True)
    stroke_data = GenericScalar(
        description="Hanzi Writer character data: {strokes, medians, radStrokes}"
    )
    words = graphene.List(
        graphene.NonNull(lambda: WordType),
        required=True,
        limit=graphene.Int(default_value=10),
        description="Most common words containing this character",
    )

    def resolve_stroke_data(char: Character, info):
        strokes = list(char.strokes.all())
        return {
            "strokes": [s.path for s in strokes],
            "medians": [s.median for s in strokes],
            "radStrokes": [s.order for s in strokes if s.is_radical],
        }

    def resolve_words(char: Character, info, limit):
        return (
            char.words.filter(frequency_rank__isnull=False)
            .exclude(simplified=char.hanzi)
            .order_by("frequency_rank")[: min(limit, 50)]
        )


class WordType(graphene.ObjectType):
    id = graphene.ID(required=True)
    simplified = graphene.String(required=True)
    traditional = graphene.String()
    pinyin = graphene.String(required=True)
    definition = graphene.String(required=True)
    definition_zh = graphene.String(
        required=True, description="Chinese definition; empty if none"
    )
    frequency_rank = graphene.Int()
    hsk_level = graphene.Int()
    characters = graphene.List(graphene.NonNull(CharacterType), required=True)

    def resolve_characters(word: Word, info):
        return word.characters.order_by("wordcharacter__position")


class RelatedItemType(graphene.ObjectType):
    key = graphene.String(required=True)
    kind = graphene.String(required=True, description="CHARACTER or WORD")
    hanzi = graphene.String(required=True)
    pinyin = graphene.String(required=True)
    definition = graphene.String(required=True)
    definition_zh = graphene.String(required=True)
    frequency_rank = graphene.Int()
    hsk_level = graphene.Int()
    character = graphene.Field(CharacterType)
    word = graphene.Field(WordType)

    @staticmethod
    def build(item: Character | Word):
        is_char = isinstance(item, Character)
        return RelatedItemType(
            key=remediation.item_key(item),
            kind="CHARACTER" if is_char else "WORD",
            hanzi=item.hanzi if is_char else item.simplified,
            pinyin=" / ".join(item.pinyin) if is_char else item.pinyin,
            definition=item.definition,
            definition_zh=item.definition_zh,
            frequency_rank=item.frequency_rank,
            hsk_level=item.hsk_level,
            character=item if is_char else None,
            word=None if is_char else item,
        )


class SentenceTokenType(graphene.ObjectType):
    text = graphene.String(required=True)
    pinyin = graphene.String(required=True, description="Empty for punctuation")


class SentenceType(graphene.ObjectType):
    id = graphene.ID(required=True)
    chinese = graphene.String(required=True)
    english = graphene.String(required=True)
    tokens = graphene.List(graphene.NonNull(SentenceTokenType), required=True)

    def resolve_tokens(sentence, info):
        return [SentenceTokenType(text=t, pinyin=p) for t, p in sentence.tokens]


# ---------------------------------------------------------------------------
# Study types
# ---------------------------------------------------------------------------


class IntervalPreviewType(graphene.ObjectType):
    rating = graphene.String(required=True)
    seconds = graphene.Float(required=True)
    label = graphene.String(required=True)


class CardType(graphene.ObjectType):
    id = graphene.ID(required=True)
    state = graphene.String(required=True)
    due = graphene.DateTime(required=True)
    interval_days = graphene.Float(required=True)
    ease = graphene.Float(required=True)
    reps = graphene.Int(required=True)
    lapses = graphene.Int(required=True)
    hanzi = graphene.String(required=True)
    character = graphene.Field(CharacterType)
    word = graphene.Field(WordType)
    interval_preview = graphene.List(
        graphene.NonNull(IntervalPreviewType), required=True
    )
    examples = graphene.List(
        graphene.NonNull(SentenceType),
        required=True,
        description="Short example sentences using the card's word/character",
    )

    def resolve_id(card: Card, info):
        return card.pk or f"{PREVIEW}{card.deck_id}:{card.hanzi}"

    def resolve_due(card: Card, info):
        return card.due or timezone.now()

    def resolve_examples(card: Card, info):
        item = card.word or card.character
        return [e.sentence for e in item.examples.select_related("sentence")]

    def resolve_interval_preview(card: Card, info):
        if not card.pk:
            return []
        preview = scheduler.preview(card, card.deck, timezone.now())
        return [
            IntervalPreviewType(
                rating=r,
                seconds=d.total_seconds(),
                label="never" if r == Review.Rating.KNOWN else _humanize(d),
            )
            for r, d in preview.items()
        ]


class RelatedGroupType(graphene.ObjectType):
    """Related vocab for one of the card's characters (a tab)."""

    hanzi = graphene.String(required=True)
    items = graphene.List(graphene.NonNull(RelatedItemType), required=True)
    required = graphene.Int(
        required=True, description="Items to open in this group (remediation)"
    )
    done = graphene.Int(required=True)


class RemediationStepType(graphene.ObjectType):
    index = graphene.Int(required=True)
    type = graphene.String(required=True)
    config = GenericScalar(required=True)
    required = graphene.Int(required=True)
    done = graphene.Int(required=True)
    satisfied = graphene.Boolean(required=True)
    # DRAW_STROKES
    draw_targets = graphene.List(graphene.NonNull(graphene.String))
    draw_progress = GenericScalar(description="{hanzi: clean drawings so far}")
    # EXPLORE_RELATED
    related_items = graphene.List(graphene.NonNull(RelatedItemType))
    related_groups = graphene.List(graphene.NonNull(RelatedGroupType))
    opened_keys = graphene.List(graphene.NonNull(graphene.String))
    # TYPE_PINYIN
    attempts = graphene.Int()


class RemediationType(graphene.ObjectType):
    id = graphene.ID(required=True)
    status = graphene.String(required=True)
    current_step = graphene.Int(required=True)
    card = graphene.Field(CardType, required=True)
    steps = graphene.List(graphene.NonNull(RemediationStepType), required=True)

    def resolve_steps(rem, info):
        out = []
        for i, (step, progress) in enumerate(zip(rem.steps, rem.progress)):
            required = remediation.required_count(step, progress)
            done = remediation.done_count(step, progress)
            node = RemediationStepType(
                index=i,
                type=step["type"],
                config=step,
                required=required,
                done=min(done, required),
                satisfied=done >= required,
            )
            if step["type"] == remediation.DRAW_STROKES:
                # Postgres jsonb doesn't keep key order: use the word's order
                node.draw_targets = sorted(
                    progress["completed"], key=rem.card.hanzi.find
                )
                node.draw_progress = progress["completed"]
            elif step["type"] == remediation.EXPLORE_RELATED:
                groups = remediation.explore_groups(progress)
                keys = list(dict.fromkeys(k for g in groups for k in g["items"]))
                built = {
                    remediation.item_key(i): RelatedItemType.build(i)
                    for i in remediation.load_items(keys)
                }
                opened = set(progress["opened"])
                node.related_items = [built[k] for k in keys if k in built]
                node.related_groups = []
                for g in groups:
                    need = min(step["minOpened"], len(g["items"]))
                    node.related_groups.append(
                        RelatedGroupType(
                            hanzi=g["hanzi"],
                            items=[built[k] for k in g["items"] if k in built],
                            required=need,
                            done=min(need, len(opened & set(g["items"]))),
                        )
                    )
                node.opened_keys = progress["opened"]
            elif step["type"] == remediation.TYPE_PINYIN:
                node.attempts = progress["attempts"]
            out.append(node)
        return out


class DeckType(graphene.ObjectType):
    id = graphene.ID(required=True)
    name = graphene.String(required=True)
    card_kind = graphene.String(required=True)
    new_cards_per_day = graphene.Int(required=True)
    learning_steps = graphene.List(graphene.NonNull(graphene.Float), required=True)
    graduating_interval_days = graphene.Float(required=True)
    easy_interval_days = graphene.Float(required=True)
    relearn_delay_minutes = graphene.Int(required=True)
    failure_steps = GenericScalar(required=True)
    card_count = graphene.Int(required=True)

    def resolve_learning_steps(deck, info):
        return deck.learning_steps or scheduler.DEFAULT_LEARNING_STEPS

    def resolve_card_count(deck, info):
        return deck.cards.exclude(state=Card.State.NEW).count()


class QueueCountsType(graphene.ObjectType):
    new = graphene.Int(required=True)
    learning = graphene.Int(required=True)
    review = graphene.Int(required=True)


class StudyStateType(graphene.ObjectType):
    deck = graphene.Field(DeckType, required=True)
    card = graphene.Field(CardType, description="Card to show, if any")
    remediation = graphene.Field(
        RemediationType, description="Failure tasks blocking the queue, if any"
    )
    counts = graphene.Field(QueueCountsType, required=True)
    next_due_at = graphene.DateTime()


class StrokeMatchType(graphene.ObjectType):
    drawn_index = graphene.Int(required=True)
    ref_index = graphene.Int(required=True)
    score = graphene.Float(required=True, description="0..1")
    correct_direction = graphene.Boolean(required=True)


class RecognitionType(graphene.ObjectType):
    hanzi = graphene.String(required=True)
    accuracy = graphene.Float(required=True)


class DrawingResultType(graphene.ObjectType):
    accuracy = graphene.Float(required=True, description="0..100")
    shape = graphene.Float(required=True)
    drawn_strokes = graphene.Int(required=True)
    expected_strokes = graphene.Int(required=True)
    in_order = graphene.Int(required=True)
    correct_direction = graphene.Int(required=True)
    matches = graphene.List(graphene.NonNull(StrokeMatchType), required=True)
    recognized = graphene.List(
        graphene.NonNull(RecognitionType),
        required=True,
        description="Characters the drawing most resembles, best first",
    )

    @staticmethod
    def build(score, strokes):
        return DrawingResultType(
            accuracy=score.accuracy,
            shape=score.shape,
            drawn_strokes=score.drawn_strokes,
            expected_strokes=score.expected_strokes,
            in_order=score.in_order,
            correct_direction=score.correct_direction,
            matches=[StrokeMatchType(**vars(m)) for m in score.matches],
            recognized=[
                RecognitionType(hanzi=h, accuracy=a)
                for h, a in drawing.recognise(strokes)
            ],
        )


class FailureStepTypeInfo(graphene.ObjectType):
    type = graphene.String(required=True)
    defaults = GenericScalar(required=True)


# ---------------------------------------------------------------------------
# Query
# ---------------------------------------------------------------------------


class DeckItemType(graphene.ObjectType):
    """A row in the deck browser: a card, or something not in the deck yet."""

    key = graphene.String(required=True)
    hanzi = graphene.String(required=True)
    pinyin = graphene.String(required=True)
    definition = graphene.String(required=True)
    definition_zh = graphene.String(required=True)
    frequency_rank = graphene.Int()
    hsk_level = graphene.Int()
    state = graphene.String(
        required=True, description="Card state, or UPCOMING if not in the deck"
    )
    due = graphene.DateTime()
    reps = graphene.Int(required=True)
    lapses = graphene.Int(required=True)
    card_id = graphene.ID()

    @staticmethod
    def build(item):
        card = item if isinstance(item, Card) else None
        subject = card.subject if card else item
        is_char = isinstance(subject, Character)
        return DeckItemType(
            key=str(card.pk) if card else f"upcoming-{subject.pk}",
            hanzi=subject.hanzi if is_char else subject.simplified,
            pinyin=" / ".join(subject.pinyin) if is_char else subject.pinyin,
            definition=subject.definition,
            definition_zh=subject.definition_zh,
            frequency_rank=subject.frequency_rank,
            hsk_level=subject.hsk_level,
            state=card.state if card else "UPCOMING",
            due=card.due if card else None,
            reps=card.reps if card else 0,
            lapses=card.lapses if card else 0,
            card_id=card.pk if card else None,
        )


class DeckItemsType(graphene.ObjectType):
    total = graphene.Int(required=True)
    items = graphene.List(graphene.NonNull(DeckItemType), required=True)


class Query(graphene.ObjectType):
    character = graphene.Field(CharacterType, hanzi=graphene.String(required=True))
    word = graphene.Field(WordType, simplified=graphene.String(required=True))
    decks = graphene.List(graphene.NonNull(DeckType), required=True)
    deck = graphene.Field(DeckType, id=graphene.ID(required=True))
    deck_items = graphene.Field(
        DeckItemsType,
        required=True,
        deck_id=graphene.ID(required=True),
        filter=graphene.String(default_value="ALL"),
        query=graphene.String(default_value=""),
        offset=graphene.Int(default_value=0),
        limit=graphene.Int(default_value=50),
        description="Browse a deck's cards (or, with UPCOMING, what's next)",
    )
    card = graphene.Field(
        CardType,
        id=graphene.ID(),
        deck_id=graphene.ID(),
        hanzi=graphene.String(),
        description=(
            "A card by id, or a preview of a character/word not in the deck "
            "yet (deckId + hanzi)"
        ),
    )
    study = graphene.Field(StudyStateType, deck_id=graphene.ID(required=True))
    related_items = graphene.List(
        graphene.NonNull(RelatedItemType),
        required=True,
        card_id=graphene.ID(required=True),
        limit=graphene.Int(default_value=12),
        description="Vocab sharing characters with a card, most common first",
    )
    related_groups = graphene.List(
        graphene.NonNull(RelatedGroupType),
        required=True,
        card_id=graphene.ID(required=True),
        limit=graphene.Int(default_value=12),
        description="Related vocab per character of the card (one tab each)",
    )
    score_drawing = graphene.Field(
        DrawingResultType,
        hanzi=graphene.String(required=True),
        strokes=GenericScalar(
            required=True, description="[[[x, y], ...], ...] in the 1024 box"
        ),
        description="Score a freely drawn character and recognise it",
    )
    failure_step_types = graphene.List(
        graphene.NonNull(FailureStepTypeInfo), required=True
    )

    def resolve_character(root, info, hanzi):
        return Character.objects.filter(hanzi=hanzi).first()

    def resolve_word(root, info, simplified):
        return Word.objects.filter(simplified=simplified).first()

    def resolve_decks(root, info):
        return Deck.objects.order_by("datetime_created")

    def resolve_deck(root, info, id):
        return get_deck(info, id)

    def resolve_deck_items(root, info, deck_id, filter, query, offset, limit):
        deck = get_deck(info, deck_id)
        try:
            page = browse.browse(deck, filter, query, offset, limit)
        except browse.BrowseError as e:
            raise GraphQLError(str(e))
        return DeckItemsType(
            total=page.total, items=[DeckItemType.build(i) for i in page.items]
        )

    def resolve_card(root, info, id=None, deck_id=None, hanzi=None):
        if id:
            return get_card(info, id, allow_preview=True)
        if not (deck_id and hanzi):
            raise GraphQLError("Give id, or deckId and hanzi")
        return preview_card(get_deck(info, deck_id), hanzi)

    def resolve_study(root, info, deck_id):
        return study.get_state(get_deck(info, deck_id))

    def resolve_score_drawing(root, info, hanzi, strokes):
        char = Character.objects.filter(hanzi=hanzi, stroke_count__gt=0).first()
        if not char:
            raise GraphQLError(f"No stroke data for {hanzi}")
        try:
            strokes = drawing.clean_input(strokes)
        except (TypeError, ValueError, IndexError) as e:
            raise GraphQLError(f"Invalid drawing: {e}")
        return DrawingResultType.build(drawing.score_drawing(char, strokes), strokes)

    def resolve_related_items(root, info, card_id, limit):
        card = get_card(info, card_id, allow_preview=True)
        items = remediation.related_items(card, max(1, min(limit, 50)))
        return [RelatedItemType.build(item) for item in items]

    def resolve_related_groups(root, info, card_id, limit):
        card = get_card(info, card_id, allow_preview=True)
        return [
            RelatedGroupType(
                hanzi=hanzi,
                items=[RelatedItemType.build(i) for i in items],
                required=0,
                done=0,
            )
            for hanzi, items in remediation.related_groups(
                card, max(1, min(limit, 50))
            )
        ]

    def resolve_failure_step_types(root, info):
        return [
            FailureStepTypeInfo(type=t, defaults=d)
            for t, d in remediation.STEP_DEFAULTS.items()
        ]


# ---------------------------------------------------------------------------
# Mutations
# ---------------------------------------------------------------------------


class DeckInput(graphene.InputObjectType):
    name = graphene.String()
    card_kind = graphene.String(description="CHARACTER or WORD (create only)")
    new_cards_per_day = graphene.Int()
    learning_steps = graphene.List(graphene.NonNull(graphene.Float))
    graduating_interval_days = graphene.Float()
    easy_interval_days = graphene.Float()
    relearn_delay_minutes = graphene.Int()
    failure_steps = GenericScalar()


def _apply_deck_input(deck: Deck, data: DeckInput):
    for field in (
        "name",
        "new_cards_per_day",
        "graduating_interval_days",
        "easy_interval_days",
        "relearn_delay_minutes",
    ):
        if data.get(field) is not None:
            setattr(deck, field, data[field])
    if data.get("learning_steps") is not None:
        if not data.learning_steps or any(s <= 0 for s in data.learning_steps):
            raise GraphQLError("learningSteps must be positive minutes")
        deck.learning_steps = data.learning_steps
    if data.get("failure_steps") is not None:
        try:
            deck.failure_steps = remediation.validate_steps(data.failure_steps)
        except remediation.RemediationError as e:
            raise GraphQLError(str(e))


class CreateDeck(graphene.Mutation):
    class Arguments:
        input = DeckInput(required=True)

    deck = graphene.Field(DeckType, required=True)

    def mutate(root, info, input):
        if input.get("card_kind") not in Deck.CardKind.values:
            raise GraphQLError("cardKind must be CHARACTER or WORD")
        deck = Deck(
            name=input.get("name") or "My deck",
            card_kind=input.card_kind,
            learning_steps=scheduler.DEFAULT_LEARNING_STEPS,
            failure_steps=remediation.validate_steps(
                [{"type": remediation.DRAW_STROKES}]
            ),
        )
        _apply_deck_input(deck, input)
        deck.save()
        return CreateDeck(deck=deck)


class UpdateDeck(graphene.Mutation):
    class Arguments:
        id = graphene.ID(required=True)
        input = DeckInput(required=True)

    deck = graphene.Field(DeckType, required=True)

    def mutate(root, info, id, input):
        deck = get_deck(info, id)
        _apply_deck_input(deck, input)
        deck.save()
        return UpdateDeck(deck=deck)


class DeleteDeck(graphene.Mutation):
    class Arguments:
        id = graphene.ID(required=True)

    ok = graphene.Boolean(required=True)

    def mutate(root, info, id):
        get_deck(info, id).delete()
        return DeleteDeck(ok=True)


class AnswerCard(graphene.Mutation):
    class Arguments:
        card_id = graphene.ID(required=True)
        rating = graphene.String(required=True, description="AGAIN/HARD/GOOD/EASY")
        duration_ms = graphene.Int()

    study = graphene.Field(StudyStateType, required=True)

    def mutate(root, info, card_id, rating, duration_ms=None):
        card = get_card(info, card_id)
        try:
            study.answer(card, rating, duration_ms)
        except study.StudyError as e:
            raise GraphQLError(str(e))
        return AnswerCard(study=study.get_state(card.deck))


class StudyMore(graphene.Mutation):
    """Allow more new cards today beyond the deck's daily limit."""

    class Arguments:
        deck_id = graphene.ID(required=True)
        count = graphene.Int(default_value=10)

    study = graphene.Field(StudyStateType, required=True)

    def mutate(root, info, deck_id, count):
        deck = get_deck(info, deck_id)
        study.study_more(deck, max(1, min(count, 100)))
        return StudyMore(study=study.get_state(deck))


class AddToDeck(graphene.Mutation):
    """Add a character/word (e.g. from a related list) as a new card."""

    class Arguments:
        deck_id = graphene.ID(required=True)
        hanzi = graphene.String(required=True)

    card = graphene.Field(CardType, required=True)

    def mutate(root, info, deck_id, hanzi):
        deck = get_deck(info, deck_id)
        subject = (
            Character.objects.filter(hanzi=hanzi).first()
            if deck.card_kind == Deck.CardKind.CHARACTER
            else Word.objects.filter(simplified=hanzi).first()
        )
        if not subject:
            raise GraphQLError(f"{hanzi} isn't a {deck.card_kind.lower()}")
        return AddToDeck(card=study.add_card(deck, subject, timezone.now()))


class EditCard(graphene.Mutation):
    """Change a card from the deck browser: STUDY_NOW, KNOWN or RESET."""

    class Arguments:
        card_id = graphene.ID(required=True)
        action = graphene.String(required=True)

    card = graphene.Field(CardType, required=True)

    def mutate(root, info, card_id, action):
        card = get_card(info, card_id)
        try:
            return EditCard(card=browse.apply_action(card, action))
        except browse.BrowseError as e:
            raise GraphQLError(str(e))


def _remediation_call(fn, *args):
    try:
        return fn(*args)
    except remediation.RemediationError as e:
        raise GraphQLError(str(e))
    except remediation.Remediation.DoesNotExist:
        raise GraphQLError("Remediation not found")


class CompleteStrokeQuiz(graphene.Mutation):
    class Arguments:
        remediation_id = graphene.ID(required=True)
        hanzi = graphene.String(required=True)
        mistakes = graphene.Int(required=True)

    remediation = graphene.Field(RemediationType, required=True)
    counted = graphene.Boolean(
        required=True, description="False when the drawing had too many mistakes"
    )
    study = graphene.Field(StudyStateType, required=True)

    def mutate(root, info, remediation_id, hanzi, mistakes):
        rem, counted = _remediation_call(
            remediation.complete_stroke_quiz,
            remediation_id,
            hanzi,
            mistakes,
        )
        return CompleteStrokeQuiz(
            remediation=rem, counted=counted, study=study.get_state(rem.card.deck)
        )


class SubmitFreeDrawing(graphene.Mutation):
    class Arguments:
        remediation_id = graphene.ID(required=True)
        hanzi = graphene.String(required=True)
        strokes = GenericScalar(required=True)

    remediation = graphene.Field(RemediationType, required=True)
    result = graphene.Field(DrawingResultType, required=True)
    counted = graphene.Boolean(
        required=True, description="False when accuracy is below the step's minimum"
    )
    study = graphene.Field(StudyStateType, required=True)

    def mutate(root, info, remediation_id, hanzi, strokes):
        rem, score, counted = _remediation_call(
            remediation.submit_free_drawing, remediation_id, hanzi, strokes
        )
        return SubmitFreeDrawing(
            remediation=rem,
            result=DrawingResultType.build(score, drawing.clean_input(strokes)),
            counted=counted,
            study=study.get_state(rem.card.deck),
        )


class SkipRemediation(graphene.Mutation):
    """Skip a failed card's remaining tasks and move on."""

    class Arguments:
        remediation_id = graphene.ID(required=True)

    study = graphene.Field(StudyStateType, required=True)

    def mutate(root, info, remediation_id):
        rem = _remediation_call(remediation.skip, remediation_id)
        return SkipRemediation(study=study.get_state(rem.card.deck))


class OpenRelatedItem(graphene.Mutation):
    class Arguments:
        remediation_id = graphene.ID(required=True)
        key = graphene.String(required=True)

    remediation = graphene.Field(RemediationType, required=True)
    study = graphene.Field(StudyStateType, required=True)

    def mutate(root, info, remediation_id, key):
        rem = _remediation_call(remediation.open_related, remediation_id, key)
        return OpenRelatedItem(remediation=rem, study=study.get_state(rem.card.deck))


class SubmitPinyin(graphene.Mutation):
    class Arguments:
        remediation_id = graphene.ID(required=True)
        answer = graphene.String(required=True)

    remediation = graphene.Field(RemediationType, required=True)
    correct = graphene.Boolean(required=True)
    expected = graphene.String(required=True)
    study = graphene.Field(StudyStateType, required=True)

    def mutate(root, info, remediation_id, answer):
        rem, correct, expected = _remediation_call(
            remediation.submit_pinyin, remediation_id, answer
        )
        return SubmitPinyin(
            remediation=rem,
            correct=correct,
            expected=expected,
            study=study.get_state(rem.card.deck),
        )


class Mutation(graphene.ObjectType):
    create_deck = CreateDeck.Field()
    update_deck = UpdateDeck.Field()
    delete_deck = DeleteDeck.Field()
    answer_card = AnswerCard.Field()
    study_more = StudyMore.Field()
    add_to_deck = AddToDeck.Field()
    edit_card = EditCard.Field()
    complete_stroke_quiz = CompleteStrokeQuiz.Field()
    submit_free_drawing = SubmitFreeDrawing.Field()
    open_related_item = OpenRelatedItem.Field()
    skip_remediation = SkipRemediation.Field()
    submit_pinyin = SubmitPinyin.Field()
