import assert from 'node:assert/strict';
import test from 'node:test';
import { advanceQuiz, beginQuiz, hasPractice, readNotes, showFeedback } from '../src/quizFlow.js';

const question = (index) => ({ index, text: 'Какой код ответа означает превышение лимита?', choices: ['429', '401', '403', '503'] });
const first = { attempt: 'a', mode: 'ai', count: 5, question: question(0) };
const answer = { correct: 0, topic: 'Лимиты', explanation: 'Превышен лимит.', source_text: '429 — превышение лимита.' };
const summary = {
  count: 5, score: 4, review_count: 1, recommendation: 'Повторите тему «Лимиты».',
  topics: [{ topic: 'Лимиты', correct: 4, total: 5 }],
};

test('answer feedback stays visible until advance, then choice and feedback reset', () => {
  let state = beginQuiz(first, false);
  for (let index = 0; index < first.count; index++) {
    assert.equal(state.question.index, index);
    assert.equal(state.choice, null);
    assert.equal(state.feedback, undefined);
    const choice = index === 1 ? 2 : 0;
    const result = index === 4 ? { ...answer, summary } : { ...answer, next: question(index + 1) };
    const reviewed = showFeedback({ ...state, choice }, result);
    assert.equal(reviewed.choice, choice);
    assert.equal(reviewed.feedback.correct, 0);
    assert.equal(reviewed.summary, undefined);
    state = advanceQuiz(reviewed);
  }
  assert.deepEqual(state.summary, summary);
});

test('review can contain one question and has its own server-supplied result', () => {
  const review = beginQuiz({ ...first, mode: 'practice', attempt: 'r', count: 1 }, true);
  assert.equal(review.attempt, 'r');
  assert.equal(review.review, true);
  assert.equal(review.mode, 'practice');
  const final = {
    ...summary, score: 0, count: 1, review_count: 0,
    topics: [{ topic: 'Лимиты', correct: 0, total: 1 }],
  };
  assert.deepEqual(advanceQuiz(showFeedback({ ...review, choice: 1 }, { ...answer, summary: final })).summary, final);
});

test('an out-of-order question, a missing source, or a bogus grade cannot advance a quiz', () => {
  assert.throws(() => beginQuiz({ ...first, question: question(3) }, false));
  assert.throws(() => beginQuiz({ ...first, count: 0 }, false));
  const session = { ...beginQuiz(first, false), choice: 0 };
  for (const invalid of [{ next: question(3) }, { correct: 4 }, { source_text: '' }, { summary }]) {
    assert.throws(() => showFeedback(session, { ...answer, next: question(1), ...invalid }));
    assert.equal(session.choice, 0);
    assert.equal(session.question.index, 0);
  }
  const last = { ...session, question: question(4) };
  assert.throws(() => showFeedback(last, { ...answer, summary: { ...summary, score: 6 } }));
});

test('only lessons with a practice bank can offer offline questions on failure', () => {
  assert.equal(hasPractice({ practice_available: false }), false);
  assert.equal(hasPractice({ mode: 'ai', prebuilt: true, practice_available: false }), false);
  assert.equal(hasPractice({ mode: 'ai', prebuilt: true }), false);
  assert.equal(hasPractice({ material_label: 'Презентация' }), false);
  assert.equal(hasPractice({ material_label: 'Конспект', practice_available: true }), true);
  assert.equal(hasPractice({ mode: 'ai' }), true);
});

test('reading notes keeps all fragments in order and rejects missing or unusable text', () => {
  const notes = { label: 'Расшифровка', fragments: Array.from({ length: 20 }, (_, i) => String(i)) };
  assert.deepEqual(readNotes(notes), notes);
  for (const fragments of [[], null, [''], ['Текст', {}], 'Текст']) {
    assert.throws(() => readNotes({ ...notes, fragments }));
  }
});

test('the explanation keeps the document label and source text supplied by Lectro', () => {
  const session = { ...beginQuiz(first, false), choice: 1 };
  const result = { ...answer, next: question(1), source_label: 'Презентация' };
  const state = showFeedback(session, result);
  assert.equal(state.feedback.source_label, 'Презентация');
  assert.equal(state.feedback.source_text, answer.source_text);
  assert.throws(() => showFeedback(session, { ...result, source_label: [] }));
});
