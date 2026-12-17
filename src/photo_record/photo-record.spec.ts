import { inspect } from 'node:util';
/**
 * The photo against the record: a pure comparison of one product's photo
 * readings with its recorded facts. Invented products only.
 */
import {
  comparePhotoWithRecord,
  sureConfidenceSetting,
  summary,
  summaryKo,
  type MaterialClasses,
  type Observation,
  type RecordedFact,
} from './photo-record';

const obs = (field: string, ...values: string[]): Observation[] =>
  values.map((value) => ({
    field,
    answerKind: 'value',
    value,
    confidence: 0.9,
    imageId: 7,
  }));
/** The retailer's top-level image categories: the tree the photo's category is read in. */
const TREE = { topCategories: ['완구', '주방가전'] };
const unsure = (field: string, value: string): Observation[] => [
  { field, answerKind: 'value', value, confidence: 0.5, imageId: 7 },
];
const notVisible = (field: string): Observation[] => [
  { field, answerKind: 'not_visible', value: null, confidence: 1, imageId: 7 },
];
const fact = (field: string, value: string, source = 'ERP'): RecordedFact => ({
  field,
  value,
  source,
});

/** The engine's classes, as supplied by the test dictionary, word by word. */
const classes: MaterialClasses = (text: string) => {
  const map: Record<string, string[]> = {
    wood: ['wood'],
    abs: ['plastic'],
    plastic: ['plastic'],
    glass: ['glass'],
    fabric: ['textile'],
    polyester: ['textile'],
    metal: ['metal'],
    rubber: ['rubber_silicone'],
    'tempered glass': ['glass'],
  };
  const t = text.trim().toLowerCase();
  if (t === 'pe') return { classes: [], ambiguous: true };
  return { classes: map[t] ?? [], ambiguous: false };
};

describe('comparePhotoWithRecord: material', () => {
  it('contradicts when the classes share none (wood against ABS plastic, through the word fallback)', () => {
    const lines = comparePhotoWithRecord(
      obs('material_appearance', 'Wood'),
      [fact('material', 'ABS plastic')],
      classes,
    );
    expect(lines).toEqual([
      expect.objectContaining({
        field: 'material',
        state: 'contradicts',
        photo: ['Wood'],
        record: 'ABS plastic',
      }),
    ]);
  });

  it('agrees when a class is shared, and notes what else the photo shows', () => {
    const [line] = comparePhotoWithRecord(
      obs('material_appearance', 'Fabric', 'Plastic'),
      [fact('material', 'polyester')],
      classes,
    );
    expect(line.state).toBe('agrees');
    expect(line.note).toContain('the photo also shows: plastic');
  });

  it('adds when the record holds no material', () => {
    const [line] = comparePhotoWithRecord(
      obs('material_appearance', 'Glass'),
      [],
      classes,
    );
    expect(line.state).toBe('adds');
  });

  it('explains why an ambiguous record term cannot be compared', () => {
    const lines = comparePhotoWithRecord(
      obs('material_appearance', 'Plastic'),
      [fact('material', 'PE')],
      classes,
    );
    expect(lines.map((l) => [l.field, l.state])).toEqual([
      ['material', 'not_compared'],
    ]);
    expect(lines[0].note).toContain('PE');
  });
});

describe('comparePhotoWithRecord: battery', () => {
  it('contradicts a record that states no battery when a battery itself is seen', () => {
    const [line] = comparePhotoWithRecord(
      obs('battery_cue', 'battery or cell visible'),
      [fact('battery', 'no battery'), fact('battery_included', 'N')],
      classes,
    );
    expect(line.state).toBe('contradicts');
  });

  it('agrees with a record that states one', () => {
    const [line] = comparePhotoWithRecord(
      obs('battery_cue', 'battery compartment'),
      [fact('battery', 'LR44 x 3, installed')],
      classes,
    );
    expect(line.state).toBe('agrees');
  });

  it('adds when the record holds no battery fact', () => {
    const [line] = comparePhotoWithRecord(
      obs('battery_cue', 'battery compartment'),
      [],
      classes,
    );
    expect(line.state).toBe('adds');
  });
});

describe('comparePhotoWithRecord: power and category', () => {
  it('adds a power cue the record lacks', () => {
    const [line] = comparePhotoWithRecord(
      obs('power_cue', 'USB port'),
      [],
      classes,
    );
    expect(line.state).toBe('adds');
  });

  it('agrees on the category when the photo names the record path or an ancestor of it', () => {
    const [line] = comparePhotoWithRecord(
      obs('category_level_1', '완구'),
      [fact('category_path', '완구 > 구슬', 'Catalogue')],
      classes,
    );
    expect(line.state).toBe('agrees');
  });

  it('contradicts on another branch of the same tree', () => {
    const [line] = comparePhotoWithRecord(
      obs('category_level_1', '주방가전 > 저울'),
      [fact('category_path', '완구 > 구슬')],
      classes,
      TREE,
    );
    expect(line.state).toBe('contradicts');
  });
});

describe('comparePhotoWithRecord: what makes no line, and the order', () => {
  it('makes no line for what the photo cannot see, or for cues no fact answers', () => {
    const lines = comparePhotoWithRecord(
      [
        ...notVisible('battery_cue'),
        ...obs('light_cue', 'LED'),
        ...obs('printed_text', 'Q.C passed'),
      ],
      [fact('battery', 'no battery')],
      classes,
    );
    expect(lines).toEqual([]);
  });

  it('lists contradictions first, then additions, then agreements', () => {
    const lines = comparePhotoWithRecord(
      [
        ...obs('material_appearance', 'Glass'),
        ...obs('battery_cue', 'battery compartment'),
        ...obs('category_level_1', '완구'),
      ],
      [fact('material', 'glass'), fact('category_path', '주방가전')],
      classes,
      TREE,
    );
    expect(lines.map((l) => l.state)).toEqual([
      'contradicts',
      'adds',
      'agrees',
    ]);
  });
});

describe('summary', () => {
  const lines = (...states: string[]) =>
    comparePhotoWithRecord([], [], classes).concat(
      states.map((state) => ({
        field: 'material' as const,
        state: state as 'contradicts' | 'adds' | 'agrees',
        photo: [],
        confidence: null,
        imageId: null,
        record: null,
        recordSource: null,
        note: null,
        noteKo: null,
        noteCode: null,
        recordStatesNone: false,
        related: null,
      })),
    );

  it('says in plain words what the photo contradicts and adds, and never counts agreement', () => {
    expect(summary(lines('adds'))).toBe(
      'The photo shows 1 thing the record does not hold.',
    );
    expect(summary(lines('contradicts'))).toBe(
      'The photo contradicts 1 recorded fact.',
    );
    expect(
      summary(lines('contradicts', 'contradicts', 'adds', 'adds', 'agrees')),
    ).toBe(
      'The photo contradicts 2 recorded facts and shows 2 things the record does not hold.',
    );
    expect(summary(lines('agrees'))).toBe(
      'The photo raises nothing against the record',
    );
  });
});

describe('when in doubt, not compared', () => {
  const only = (lines: ReturnType<typeof comparePhotoWithRecord>) => {
    expect(lines).toHaveLength(1);
    return lines[0];
  };

  it('does not compare a photo material the class list does not know', () => {
    const line = only(
      comparePhotoWithRecord(
        obs('material_appearance', 'Rattan'),
        [fact('material', 'ABS plastic')],
        classes,
      ),
    );
    expect(line.state).toBe('not_compared');
    expect(line.note).toContain('Rattan');
  });

  it('does not compare when an unknown photo material could be the one the record names', () => {
    expect(
      only(
        comparePhotoWithRecord(
          obs('material_appearance', 'Wood', 'Other'),
          [fact('material', 'ABS plastic')],
          classes,
        ),
      ).state,
    ).toBe('not_compared');
  });

  // Changed by explicit absences and repeated observations: a compartment beside "no battery" is shown (adds), both stated
  // plainly; it is still never a contradiction (it may be sold empty).
  it('does not take a battery compartment as a contradiction of "no battery": it may be sold empty', () => {
    const line = only(
      comparePhotoWithRecord(
        obs('battery_cue', 'battery compartment'),
        [fact('battery', 'no battery')],
        classes,
      ),
    );
    expect(line.state).toBe('adds');
    expect(line.recordStatesNone).toBe(true);
  });

  it('does not take a cable or charging port as a contradiction of a battery record: it may charge the battery', () => {
    for (const cue of ['cable or plug', 'charging port', 'USB port']) {
      const line = only(
        comparePhotoWithRecord(
          obs('power_cue', cue),
          [fact('power', 'battery (LIR2032, rechargeable)')],
          classes,
        ),
      );
      expect(line.state).toBe('not_compared');
    }
  });

  it('does not let a read the model is unsure of contradict or add', () => {
    expect(
      only(
        comparePhotoWithRecord(
          unsure('material_appearance', 'Wood'),
          [fact('material', 'ABS plastic')],
          classes,
        ),
      ).state,
    ).toBe('not_compared');
    expect(
      only(
        comparePhotoWithRecord(
          unsure('battery_cue', 'battery or cell visible'),
          [],
          classes,
        ),
      ).state,
    ).toBe('not_compared');
  });

  it('does not compare a category from another tree, or one that differs only below the top level', () => {
    expect(
      only(
        comparePhotoWithRecord(
          obs('category_level_1', '완구 > 구슬'),
          [fact('category_path', 'Toys > Marbles')],
          classes,
          TREE,
        ),
      ).state,
    ).toBe('not_compared');
    expect(
      only(
        comparePhotoWithRecord(
          obs('category_level_1', '완구 > 봉제인형'),
          [fact('category_path', '완구 > 구슬')],
          classes,
          TREE,
        ),
      ).state,
    ).toBe('not_compared');
    expect(
      only(
        comparePhotoWithRecord(
          obs('category_level_1', '주방가전 > 저울'),
          [fact('category_path', '완구 > 구슬')],
          classes,
        ),
      ).state,
    ).toBe('not_compared');
  });

  it('wood against ABS contradicts, a compartment the record lacks adds', () => {
    expect(
      only(
        comparePhotoWithRecord(
          obs('material_appearance', 'Wood'),
          [fact('material', 'ABS plastic')],
          classes,
        ),
      ).state,
    ).toBe('contradicts');
    expect(
      only(
        comparePhotoWithRecord(
          obs('battery_cue', 'battery compartment'),
          [],
          classes,
        ),
      ).state,
    ).toBe('adds');
  });
});

describe('small parts', () => {
  it("adds small parts the record says nothing about, and names the record's age without judging it", () => {
    const [line, ...rest] = comparePhotoWithRecord(
      obs('small_parts_cue', 'small attached parts'),
      [fact('intended_age', '0+')],
      classes,
    );
    expect(rest).toEqual([]);
    expect(line.field).toBe('small_parts');
    expect(line.state).toBe('adds');
    expect(line.photo).toEqual(['small attached parts']);
    expect(line.related).toEqual({ field: 'intended_age', value: '0+' });
    expect(inspect(line, { depth: null })).not.toMatch(/chok|hazard|under 3|unsafe/i);
  });

  it('adds without an age when the record has none, and gives no line for an unsure read', () => {
    const [line] = comparePhotoWithRecord(
      obs('small_parts_cue', 'small loose pieces'),
      [],
      classes,
    );
    expect(line.state).toBe('adds');
    expect(line.related).toBeNull();
    expect(
      comparePhotoWithRecord(
        unsure('small_parts_cue', 'small loose pieces'),
        [],
        classes,
      )[0].state,
    ).toBe('not_compared');
  });

  it('agrees with a record that states small parts', () => {
    const [line] = comparePhotoWithRecord(
      obs('small_parts_cue', 'small loose pieces'),
      [fact('small_parts', 'yes: 30 glass marbles')],
      classes,
    );
    expect(line.state).toBe('agrees');
  });
});

describe('confidence, language and image selection', () => {
  const at = (
    field: string,
    value: string,
    imageId: number,
    confidence: number | null = 1,
  ): Observation => ({
    field,
    answerKind: 'value',
    value,
    confidence,
    imageId,
  });

  it('takes a read with no confidence value as not sure, and says why in both languages', () => {
    const [line] = comparePhotoWithRecord(
      [at('battery_cue', 'battery or cell visible', 7, null)],
      [fact('battery', 'no battery')],
      classes,
    );
    expect(line.state).toBe('not_compared');
    expect(line.note).toContain('second reading');
    expect(line.noteKo).toBeTruthy();
  });

  it('reads the sure confidence from its setting', () => {
    const [line] = comparePhotoWithRecord(
      [at('battery_cue', 'battery compartment', 7, 0.5)],
      [],
      classes,
      { sureConfidence: 0.4 },
    );
    expect(line.state).toBe('adds');
  });

  it('takes a photo value "Unknown" as not seen', () => {
    for (const value of ['Unknown', 'unknown', 'not visible']) {
      expect(
        comparePhotoWithRecord(
          obs('material_appearance', value),
          [fact('material', 'glass')],
          classes,
        ),
      ).toEqual([]);
    }
  });

  it('contradicts only a record that says the product uses no battery, in either language', () => {
    for (const value of [
      // "x", "0" and a bare "N" no longer count as "uses no battery".
      'no battery',
      'None',
      'no',
      '없음',
      '해당 없음',
      '배터리 없음',
      '전지 없음',
      '미사용',
    ]) {
      const [line] = comparePhotoWithRecord(
        obs('battery_cue', 'battery or cell visible'),
        [fact('battery', value)],
        classes,
      );
      expect([value, line.state]).toEqual([value, 'contradicts']);
    }
  });

  it('does not contradict "battery not included": the battery is sold apart', () => {
    for (const value of ['N', 'no', '미포함', '불포함']) {
      const [line] = comparePhotoWithRecord(
        obs('battery_cue', 'battery or cell visible'),
        [fact('battery_included', value)],
        classes,
      );
      expect([value, line.state]).toEqual([value, 'not_compared']);
    }
  });

  it('agrees only with a record that recognisably states a battery; an unrecognised value is not compared', () => {
    const state = (facts: RecordedFact[]) =>
      comparePhotoWithRecord(
        obs('battery_cue', 'battery compartment'),
        facts,
        classes,
      )[0].state;
    expect(state([fact('battery', 'CR2032, installed')])).toBe('agrees');
    expect(state([fact('battery', '전지 AA 2개')])).toBe('agrees');
    expect(state([fact('battery_included', 'Y')])).toBe('agrees');
    expect(state([fact('battery_included', '포함')])).toBe('agrees');
    expect(state([fact('battery', 'see the manual')])).toBe('not_compared');
  });

  it('names the image the deciding cue came from', () => {
    const [line] = comparePhotoWithRecord(
      [
        at('battery_cue', 'battery compartment', 7),
        at('battery_cue', 'battery or cell visible', 9),
      ],
      [fact('battery', 'no battery')],
      classes,
    );
    expect(line.state).toBe('contradicts');
    expect(line.imageId).toBe(9);
  });

  it('gives every not-compared reason and the summary in Korean too', () => {
    const lines = comparePhotoWithRecord(
      [
        ...obs('material_appearance', 'Rattan'),
        ...obs('battery_cue', 'battery compartment'),
        ...obs('power_cue', 'charging port'),
      ],
      [
        fact('material', 'ABS plastic'),
        fact('battery_included', '미포함'),
        fact('power', 'battery'),
      ],
      classes,
    );
    expect(lines.map((l) => l.state)).toEqual([
      'not_compared',
      'not_compared',
      'not_compared',
    ]);
    for (const l of lines) expect(l.noteKo).toMatch(/[가-힣]/);
    expect(summaryKo(lines)).toBe('사진은 기록과 다른 점을 보여 주지 않습니다');
    expect(
      summaryKo(
        comparePhotoWithRecord(
          obs('material_appearance', 'Wood'),
          [fact('material', 'ABS plastic')],
          classes,
        ),
      ),
    ).toBe('사진은 기록된 사실 1개와 다릅니다.');
  });
});

describe('explicit absences and repeated observations', () => {
  const none = (field: string, value: string): RecordedFact => ({
    field,
    value,
    source: 'ERP',
    kind: 'none',
  });
  const at = (
    field: string,
    value: string,
    imageId: number,
    confidence: number | null = 1,
  ): Observation => ({
    field,
    answerKind: 'value',
    value,
    confidence,
    imageId,
  });

  it('reads a record that states none, as production stores it: a battery seen contradicts it', () => {
    const [line] = comparePhotoWithRecord(
      obs('battery_cue', 'battery or cell visible'),
      [none('battery', 'no battery')],
      classes,
    );
    expect(line.state).toBe('contradicts');
    expect(line.recordStatesNone).toBe(true);
  });

  it('adds a compartment against a record that states no battery, and says both plainly', () => {
    for (const record of [
      none('battery', 'no battery'),
      fact('battery', 'no battery'),
    ]) {
      const [line] = comparePhotoWithRecord(
        obs('battery_cue', 'battery compartment'),
        [record],
        classes,
      );
      expect(line.state).toBe('adds');
      expect(line.recordStatesNone).toBe(true);
      expect(line.record).toBe('no battery');
    }
  });

  it('no longer takes "x", "0" or a bare "N" as "uses no battery"', () => {
    for (const value of ['x', '0', 'N', 'n']) {
      const [line] = comparePhotoWithRecord(
        obs('battery_cue', 'battery or cell visible'),
        [fact('battery', value)],
        classes,
      );
      expect([value, line.state]).toEqual([value, 'not_compared']);
    }
  });

  it('does not compare a cable against a record that states no power', () => {
    const [line] = comparePhotoWithRecord(
      obs('power_cue', 'cable or plug'),
      [none('power', 'no power')],
      classes,
    );
    expect(line.state).toBe('not_compared');
    expect(line.noteCode).toBe('record_states_none');
  });

  it('does not compare small parts against a record that states none; any other small-parts record agrees', () => {
    expect(
      comparePhotoWithRecord(
        obs('small_parts_cue', 'small loose pieces'),
        [none('small_parts', 'none')],
        classes,
      )[0].state,
    ).toBe('not_compared');
    expect(
      comparePhotoWithRecord(
        obs('small_parts_cue', 'small loose pieces'),
        [fact('small_parts', '없음')],
        classes,
      )[0].state,
    ).toBe('not_compared');
    expect(
      comparePhotoWithRecord(
        obs('small_parts_cue', 'small loose pieces'),
        [fact('small_parts', 'yes: 30 marbles')],
        classes,
      )[0].state,
    ).toBe('agrees');
  });

  it('shows a value seen on several images once, keeping the deciding image', () => {
    const [line] = comparePhotoWithRecord(
      [
        at('battery_cue', 'battery compartment', 7),
        at('battery_cue', 'battery compartment', 9),
      ],
      [],
      classes,
    );
    expect(line.photo).toEqual(['battery compartment']);
    expect(line.imageId).toBe(7);
  });

  it('marks a doubt that is only "unconfirmed on a second reading", so a screen can leave it out', () => {
    const [unsure] = comparePhotoWithRecord(
      [at('material_appearance', 'Wood', 7, 0.5)],
      [fact('material', 'ABS')],
      classes,
    );
    expect(unsure.noteCode).toBe('unsure');
    const [specific] = comparePhotoWithRecord(
      obs('material_appearance', 'Rattan'),
      [fact('material', 'ABS')],
      classes,
    );
    expect(specific.noteCode).toBe('material_unknown');
  });

  it('reads the sure-confidence setting, and falls back to 0.7 for anything unusable', () => {
    for (const value of [undefined, '', 'abc', '1.5', '0', '-1']) {
      expect(
        sureConfidenceSetting({ PHOTO_RECORD_SURE_CONFIDENCE: value }),
      ).toBe(0.7);
    }
    expect(sureConfidenceSetting({ PHOTO_RECORD_SURE_CONFIDENCE: '0.6' })).toBe(
      0.6,
    );
    expect(sureConfidenceSetting({ PHOTO_RECORD_SURE_CONFIDENCE: '1' })).toBe(
      1,
    );
  });
});
