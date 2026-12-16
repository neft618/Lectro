// Only Lectro grades answers. Keep its feedback on screen until the student moves on.
const text = (value) => typeof value === 'string' && value.trim().length > 0;
const within = (value, max) => Number.isInteger(value) && value >= 0 && value <= max;

export function readNotes(result) {
  if (!text(result?.label) || !Array.isArray(result.fragments) || !result.fragments.length
      || !result.fragments.every(text)) {
    throw new Error('Нет текста для подготовки.');
  }
  return { label: result.label, fragments: result.fragments };
}

export function hasPractice(quiz) {
  // Only original, built-in notes had a practice bank before the flag was added.
  return quiz.practice_available ?? (!quiz.material_label && !quiz.prebuilt);
}

function isQuestion(item, index) {
  return item?.index === index && text(item.text) && Array.isArray(item.choices)
    && item.choices.length === 4 && item.choices.every(text);
}

function isSummary(item, count) {
  return item?.count === count && within(item.score, count) && text(item.recommendation)
    && within(item.review_count, count - item.score) && Array.isArray(item.topics)
    && item.topics.length > 0
    && item.topics.every((t) => text(t?.topic) && within(t.total, count) && within(t.correct, t.total));
}

export function beginQuiz(result, review) {
  if (!text(result.attempt) || !within(result.count, 15) || !result.count ||
      !['ai', 'practice'].includes(result.mode) || !isQuestion(result.question, 0)) {
    throw new Error('Некорректный тест');
  }
  const { attempt, mode, count, question } = result;
  return { attempt, mode, count, question, review, choice: null };
}

export function showFeedback(quiz, result) {
  const { question, count } = quiz;
  const last = question.index === count - 1;
  if (!within(result.correct, question.choices.length - 1) || !text(result.explanation)
      || !text(result.source_text) || !text(result.topic)
      || (result.source_label != null && typeof result.source_label !== 'string')
      || (last ? !isSummary(result.summary, count) : result.summary || !isQuestion(result.next, question.index + 1))) {
    throw new Error('Некорректный результат проверки');
  }
  return { ...quiz, feedback: result };
}

export function advanceQuiz(quiz) {
  const { feedback, ...current } = quiz;
  if (current.question.index === current.count - 1) {
    return { ...current, summary: feedback.summary };
  }
  return { ...current, question: feedback.next, choice: null };
}
