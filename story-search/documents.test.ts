import { expect, it } from 'bun:test';
import {
  buildStorySearchDocuments, countSearchWords, PRINCIPLE_WORD_LIMIT, type StorySearchContent,
} from './documents';

const story: StorySearchContent = {
  title: 'שומר שמסר לשומר',
  storyBody: 'השומר מסר את החפץ לחבר',
  legalQuestion: 'מי אחראי אם החפץ נגנב?',
  shortAnswer: 'יש לבדוק את תנאי השמירה.',
  summaryAi: null,
  conceptsFromIndex: ['שמירה'],
  conceptsAi: [],
  expansion: 'פסקה קצרה.',
};

it('keeps a short expansion in one lexical document and embeds only the two story views', () => {
  const documents = buildStorySearchDocuments(story, 'split');
  expect(documents.map(({ kind, part, embed }) => [kind, part, embed])).toEqual([
    ['scenario', 0, true], ['principle', 0, true], ['expansion', 0, false],
  ]);
  const edited = buildStorySearchDocuments({ ...story, expansion: 'פסקה חדשה.' }, 'split');
  expect(edited[0].contentHash).toBe(documents[0].contentHash);
  expect(edited[1].contentHash).toBe(documents[1].contentHash);
  expect(edited[2].contentHash).not.toBe(documents[2].contentHash);
});

it('indexes the entire story and expansion as one document each', () => {
  const storyBody = Array.from({ length: 400 }, (_, index) => `מילה${index}`).join(' ');
  const expansion = `${storyBody}\nסוף ההרחבה עם מקור נוסף.`;
  const documents = buildStorySearchDocuments({ ...story, storyBody, expansion }, 'scenario-principle-expansion');
  expect(documents.filter(({ embed }) => embed).map(({ kind }) => kind)).toEqual(['scenario', 'principle', 'expansion']);
  expect(documents.filter(({ kind }) => kind === 'scenario')).toMatchObject([
    { part: 0, embed: true, content: `${story.title}\n${storyBody}` },
  ]);
  expect(documents.filter(({ kind }) => kind === 'expansion')).toMatchObject([
    { part: 0, embed: true, content: expansion },
  ]);
});

it('keeps separate lexical views with a combined vector and prioritizes the question and answer', () => {
  const documents = buildStorySearchDocuments({
    ...story, conceptsAi: [Array.from({ length: 260 }, (_, index) => `מושג${index}`).join(' ')],
  }, 'combined');
  expect(documents.filter(({ embed }) => embed).map(({ kind }) => kind)).toEqual(['combined']);
  const principle = documents.find(({ kind }) => kind === 'principle')!;
  expect(countSearchWords(principle.content)).toBe(PRINCIPLE_WORD_LIMIT);
  expect(principle.content.startsWith(`${story.legalQuestion}\n${story.shortAnswer}`)).toBe(true);
});

it('preserves a question and answer that exceed the supplemental word budget', () => {
  const answer = 'תוכן '.repeat(PRINCIPLE_WORD_LIMIT + 1).trim();
  const [principle] = buildStorySearchDocuments({ ...story, shortAnswer: answer }, 'split')
    .filter(({ kind }) => kind === 'principle');
  expect(principle.content).toBe(`${story.legalQuestion}\n${answer}`);
});
