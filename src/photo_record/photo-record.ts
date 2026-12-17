/**
 * The photo against the record: one product's photo readings lined up with
 * its recorded facts. A pure function: the route reads the observations, the facts and the material classes, and
 * passes them in. A photo never overwrites a fact; this only says where they meet.
 */

export interface Observation {
  field: string;
  answerKind: string;
  value: string | null;
  confidence: number | null;
  imageId: number | null;
}

export interface RecordedFact {
  field: string;
  value: string;
  source: string | null;
  /** "none" when the record states there is none (a supplier's "no battery" is stored this way). */
  kind?: 'value' | 'none';
}

/** A material text's classes, as supplied by the material dictionary. */
export type MaterialClasses = (term: string) => {
  classes: string[];
  ambiguous: boolean;
};

export type LineState = 'contradicts' | 'adds' | 'agrees' | 'not_compared';

/** What the comparison needs beyond the reads and facts: the tree the photo's category is read in. */
export interface CompareContext {
  /** The retailer's top-level image categories; without them a category is never called a contradiction. */
  topCategories?: string[];
  /** The confidence a read needs to contradict or add (the PHOTO_RECORD_SURE_CONFIDENCE setting). */
  sureConfidence?: number;
}

/**
 * When in doubt, not compared: a read below this confidence, or with none, never contradicts
 * or adds. A stored read carries 0.5 when one model gave it and 1 when two readings agree, so the default 0.7 means
 * "confirmed on a second reading".
 */
export const SURE_CONFIDENCE = 0.7;

/** A note in both languages, and a code a screen can act on ("unsure" is only "unconfirmed on a second reading"). */
type Note = { en: string; ko: string; code: string };

/** The sure-confidence setting: a number above 0 and at most 1, else 0.7. */
export function sureConfidenceSetting(
  env: Record<string, string | undefined> = process.env,
): number {
  const raw = env.PHOTO_RECORD_SURE_CONFIDENCE?.trim();
  const set = raw ? Number(raw) : Number.NaN;
  return Number.isFinite(set) && set > 0 && set <= 1 ? set : SURE_CONFIDENCE;
}

export interface PhotoLine {
  /** The recorded fact this line is about. */
  field: 'material' | 'battery' | 'power' | 'category_path' | 'small_parts';
  state: LineState;
  photo: string[];
  confidence: number | null;
  imageId: number | null;
  record: string | null;
  recordSource: string | null;
  note: string | null;
  /** Korean translation of the note. */
  noteKo: string | null;
  /** What kind of note: "unsure" (unconfirmed on a second reading) is left off screens; the others name a reason. */
  noteCode: string | null;
  /** The record states there is none (for battery: "no battery"), so the screen says so rather than "nothing". */
  recordStatesNone: boolean;
  /** Another recorded fact the reader needs beside this line, named and not judged (small parts: the record's age). */
  related: { field: string; value: string } | null;
}

const ORDER: Record<LineState, number> = {
  contradicts: 0,
  adds: 1,
  not_compared: 2,
  agrees: 3,
};

/** Terms of a recorded material, as the record lists them. */
function terms(text: string): string[] {
  return text
    .split(/[,/;&+]|\band\b/i)
    .map((t) => t.trim())
    .filter(Boolean);
}

/** The classes of a material text: each term, falling back to its single words when the whole term has none. */
function classesOf(
  text: string,
  classes: MaterialClasses,
): { classes: Set<string>; unread: string[] } {
  const out = new Set<string>();
  const unread: string[] = [];
  for (const term of terms(text)) {
    const whole = classes(term);
    if (whole.ambiguous) {
      unread.push(term);
      continue;
    }
    let found = whole.classes;
    if (!found.length) {
      found = term.split(/\s+/).flatMap((word) => {
        const w = classes(word);
        return w.ambiguous ? [] : w.classes;
      });
    }
    if (found.length) found.forEach((c) => out.add(c));
    else unread.push(term);
  }
  return { classes: out, unread };
}

/** A battery record that says the product uses no battery, in either language: the only one a battery contradicts. */
const USES_NO_BATTERY =
  /^(no battery|none|no|없음|해당 없음|배터리 없음|전지 없음|미사용|무전원)$/i;
/** A record that states none, for a field other than battery. */
const STATES_NONE = /^(none|no|없음|해당 없음)$/i;
/** "Battery included" answered no: the battery is sold apart, which a photo of one does not contradict. */
const NOT_INCLUDED = /^(n|no|not included|미포함|불포함|없음)$/i;
const INCLUDED = /^(y|yes|included|포함)$/i;
/** A battery record that recognisably states a battery. Anything else is not compared. */
const STATES_BATTERY =
  /batter|cell|\b(cr|lr|sr|lir|ag)\s?\d|\baaa?\b|\b9\s?v\b|lithium|li-ion|alkaline|button|coin|mah|배터리|전지/i;
/** A photo value that says the model saw nothing: not seen. */
const NOT_SEEN = /^(unknown|not visible|n\/a|none|-)$/i;

function seen(observations: Observation[], field: string): Observation[] {
  return observations.filter(
    (o) =>
      o.field === field &&
      o.answerKind === 'value' &&
      !!o.value?.trim() &&
      !NOT_SEEN.test(o.value.trim()),
  );
}

/** One line. The first observation is the one that decided it: its image is the line's image. */
function line(
  field: PhotoLine['field'],
  state: LineState,
  obs: Observation[],
  fact: RecordedFact | undefined,
  note: Note | null = null,
): PhotoLine {
  return {
    field,
    state,
    // A value seen on several images is shown once; the first observation (the deciding one) leads.
    photo: [...new Set(obs.map((o) => o.value as string))],
    confidence: obs.length
      ? Math.min(...obs.map((o) => o.confidence ?? 0))
      : null,
    imageId: obs[0]?.imageId ?? null,
    record: fact?.value ?? null,
    recordSource: fact?.source ?? null,
    note: note?.en ?? null,
    noteKo: note?.ko ?? null,
    noteCode: note?.code ?? null,
    recordStatesNone: false,
    related: null,
  };
}

export function comparePhotoWithRecord(
  observations: Observation[],
  facts: RecordedFact[],
  classes: MaterialClasses,
  context: CompareContext = {},
): PhotoLine[] {
  const fact = (field: string) =>
    facts.find((f) => f.field === field && f.value?.trim());
  const statesNone = (f: RecordedFact | undefined) =>
    Boolean(f && (f.kind === 'none' || STATES_NONE.test(f.value.trim())));
  /** A record that states none for a field other than battery: not compared, with that reason. */
  const noneLine = (
    field: PhotoLine['field'],
    obs: Observation[],
    recorded: RecordedFact,
    label: { en: string; ko: string },
  ) => {
    const out = line(field, 'not_compared', obs, recorded, {
      en: `the record states no ${label.en}; the photo is not compared with it`,
      ko: `기록에는 ${label.ko}이(가) 없다고 되어 있어 사진과 비교하지 않습니다`,
      code: 'record_states_none',
    });
    out.recordStatesNone = true;
    return out;
  };
  const lines: PhotoLine[] = [];
  const sureLevel = context.sureConfidence ?? SURE_CONFIDENCE;
  /** The sure reads of a field; when the photo has only unsure ones, a not-compared line says so. */
  const sureOf = (
    field: string,
    lineField: PhotoLine['field'],
  ): Observation[] => {
    const all = seen(observations, field);
    const sure = all.filter(
      (o) => o.confidence !== null && o.confidence >= sureLevel,
    );
    if (all.length && !sure.length) {
      lines.push(
        line(lineField, 'not_compared', all, fact(lineField), {
          en: 'A second reading hasn’t confirmed this detail.',
          ko: '두 번째 판독에서 이 세부 사항이 확인되지 않았습니다.',
          code: 'unsure',
        }),
      );
    }
    return sure;
  };

  // Material, by class. A photo value the class list does not know is a doubt, never a contradiction.
  const material = sureOf('material_appearance', 'material');
  if (material.length) {
    const recorded = fact('material');
    const photo = new Set<string>();
    const unknown: string[] = [];
    for (const o of material) {
      const read = classesOf(o.value as string, classes);
      read.classes.forEach((c) => photo.add(c));
      unknown.push(...read.unread);
    }
    const unknownNote: Note = {
      en: `the photo's material "${unknown.join(', ')}" is not in the material class list`,
      ko: `사진의 소재 "${unknown.join(', ')}"은(는) 소재 분류 목록에 없습니다`,
      code: 'material_unknown',
    };
    if (recorded?.kind === 'none') {
      lines.push(
        noneLine('material', material, recorded, {
          en: 'material',
          ko: '소재',
        }),
      );
    } else if (!recorded) {
      lines.push(
        photo.size
          ? line('material', 'adds', material, undefined)
          : line('material', 'not_compared', material, undefined, unknownNote),
      );
    } else {
      const record = classesOf(recorded.value, classes);
      if (!record.classes.size) {
        const term = record.unread.join(', ') || recorded.value;
        lines.push(
          line('material', 'not_compared', material, recorded, {
            en: `the record's material "${term}" names no single material class`,
            ko: `기록된 소재 "${term}"은(는) 하나의 소재 분류로 정해지지 않습니다`,
            code: 'record_material_unclassified',
          }),
        );
      } else {
        const shared = [...photo].filter((c) => record.classes.has(c));
        const extra = [...photo].filter((c) => !record.classes.has(c));
        if (shared.length) {
          lines.push(
            line(
              'material',
              'agrees',
              material,
              recorded,
              extra.length
                ? {
                    en: `the photo also shows: ${extra.join(', ')}`,
                    ko: `사진에는 다음도 보입니다: ${extra.join(', ')}`,
                    code: 'photo_shows_more',
                  }
                : null,
            ),
          );
        } else if (unknown.length) {
          lines.push(
            line('material', 'not_compared', material, recorded, unknownNote),
          );
        } else {
          lines.push(line('material', 'contradicts', material, recorded));
        }
      }
    }
  }

  // Battery. Only a battery itself seen contradicts, and only a record that says the product uses no battery.
  const battery = sureOf('battery_cue', 'battery');
  if (battery.length) {
    const recorded = fact('battery');
    const included = fact('battery_included');
    const deciding = battery.find((o) =>
      /battery or cell visible/i.test(o.value as string),
    );
    const firstDeciding = deciding
      ? [deciding, ...battery.filter((o) => o !== deciding)]
      : battery;
    const value = recorded?.value.trim() ?? '';
    if (recorded && (recorded.kind === 'none' || USES_NO_BATTERY.test(value))) {
      // The record states no battery: a battery seen contradicts it; a compartment alone is shown beside it, both
      // stated plainly.
      const out = deciding
        ? line('battery', 'contradicts', firstDeciding, recorded)
        : line('battery', 'adds', battery, recorded);
      out.recordStatesNone = true;
      lines.push(out);
    } else if (recorded && STATES_BATTERY.test(value)) {
      lines.push(line('battery', 'agrees', battery, recorded));
    } else if (recorded) {
      lines.push(
        line('battery', 'not_compared', battery, recorded, {
          en: `the record's battery value "${value}" is not one this comparison reads`,
          ko: `기록된 배터리 값 "${value}"은(는) 이 비교가 읽을 수 있는 값이 아닙니다`,
          code: 'battery_unread',
        }),
      );
    } else if (included && INCLUDED.test(included.value.trim())) {
      lines.push(line('battery', 'agrees', battery, included));
    } else if (included && NOT_INCLUDED.test(included.value.trim())) {
      lines.push(
        line('battery', 'not_compared', battery, included, {
          en: 'the record says the battery is not included: it is sold apart, which a photo does not contradict',
          ko: '기록에는 배터리가 포함되지 않는다고 되어 있습니다. 따로 판매되므로 사진과 어긋나지 않습니다',
          code: 'not_included',
        }),
      );
    } else if (included) {
      lines.push(
        line('battery', 'not_compared', battery, included, {
          en: `the record's "battery included" value "${included.value.trim()}" is not one this comparison reads`,
          ko: `기록된 배터리 포함 값 "${included.value.trim()}"은(는) 이 비교가 읽을 수 있는 값이 아닙니다`,
          code: 'battery_unread',
        }),
      );
    } else {
      lines.push(line('battery', 'adds', battery, undefined));
    }
  }

  // Power. A cable or port against a battery record is no contradiction: it may charge the battery.
  const power = sureOf('power_cue', 'power');
  if (power.length) {
    const recorded = fact('power');
    if (recorded?.kind === 'none') {
      lines.push(
        noneLine('power', power, recorded, { en: 'power', ko: '전원' }),
      );
    } else if (!recorded) {
      lines.push(line('power', 'adds', power, undefined));
    } else {
      const batteryOnly =
        /batter|배터리|전지/i.test(recorded.value) &&
        !/mains|usb|plug|adapter|콘센트/i.test(recorded.value);
      lines.push(
        batteryOnly
          ? line('power', 'not_compared', power, recorded, {
              en: 'a cable or port may only charge the battery',
              ko: '연결선이나 단자는 배터리에 전원을 넣는 용도일 수 있습니다',
              code: 'charging',
            })
          : line('power', 'agrees', power, recorded),
      );
    }
  }

  // Category: the photo's category is the record's, or one of its ancestors in the retailer's tree. It contradicts
  // only on another top-level branch of that same tree; any other difference is a doubt.
  const category = sureOf('category_level_1', 'category_path');
  if (category.length) {
    const recorded = fact('category_path');
    if (recorded?.kind === 'none') {
      lines.push(
        noneLine('category_path', category, recorded, {
          en: 'category',
          ko: '카테고리',
        }),
      );
    } else if (!recorded) {
      lines.push(line('category_path', 'adds', category, undefined));
    } else {
      const parts = (text: string) =>
        text.split('>').map((p) => p.trim().replace(/\s+/g, ' '));
      const path = parts(recorded.value);
      const photoPaths = category.map((o) => parts(o.value as string));
      const fits = photoPaths.some(
        (c) =>
          c.length <= path.length && c.every((part, i) => part === path[i]),
      );
      const tree = new Set(context.topCategories ?? []);
      if (fits) {
        lines.push(line('category_path', 'agrees', category, recorded));
      } else if (!tree.has(path[0])) {
        lines.push(
          line('category_path', 'not_compared', category, recorded, {
            en: "the record's category is not in the tree the photo is read in",
            ko: '기록된 카테고리가 사진 판독에 쓰는 분류 체계에 없습니다',
            code: 'category_tree',
          }),
        );
      } else if (photoPaths.some((c) => c[0] === path[0])) {
        lines.push(
          line('category_path', 'not_compared', category, recorded, {
            en: 'the photo agrees on the top category; only the subcategory differs',
            ko: '상위 카테고리는 같고 하위 카테고리만 다릅니다',
            code: 'category_sub',
          }),
        );
      } else {
        lines.push(line('category_path', 'contradicts', category, recorded));
      }
    }
  }

  // Small parts the product visibly has: what the photo shows, not a legal conclusion.
  // The record's age is named beside it, unjudged.
  const smallParts = sureOf('small_parts_cue', 'small_parts');
  if (smallParts.length) {
    const recorded = fact('small_parts');
    const age = fact('intended_age');
    // A record that states none is not compared: the photo's small parts may be packing or a part the record left
    // out. Any other small-parts record agrees.
    const out =
      recorded && statesNone(recorded)
        ? noneLine('small_parts', smallParts, recorded, {
            en: 'small parts',
            ko: '작은 부품',
          })
        : line(
            'small_parts',
            recorded ? 'agrees' : 'adds',
            smallParts,
            recorded,
          );
    out.related = age ? { field: 'intended_age', value: age.value } : null;
    lines.push(out);
  }

  return lines.sort((a, b) => ORDER[a.state] - ORDER[b.state]);
}

/** A one-line summary that never presents agreement as a finding. */
export function summary(lines: PhotoLine[]): string {
  const n = (s: LineState) => lines.filter((l) => l.state === s).length;
  const parts: string[] = [];
  const c = n('contradicts');
  const a = n('adds');
  if (c) parts.push(`contradicts ${c} recorded fact${c === 1 ? '' : 's'}`);
  if (a)
    parts.push(
      `shows ${a} thing${a === 1 ? '' : 's'} the record does not hold`,
    );
  return parts.length
    ? `The photo ${parts.join(' and ')}.`
    : 'The photo raises nothing against the record';
}

/** The same summary in Korean (the agent and a Korean reader read it). Agreement is never counted. */
export function summaryKo(lines: PhotoLine[]): string {
  const c = lines.filter((l) => l.state === 'contradicts').length;
  const a = lines.filter((l) => l.state === 'adds').length;
  if (c && a)
    return `사진은 기록된 사실 ${c}개와 다르고, 기록에 없는 것 ${a}개를 보여 줍니다.`;
  if (c) return `사진은 기록된 사실 ${c}개와 다릅니다.`;
  if (a) return `사진은 기록에 없는 것 ${a}개를 보여 줍니다.`;
  return '사진은 기록과 다른 점을 보여 주지 않습니다';
}
