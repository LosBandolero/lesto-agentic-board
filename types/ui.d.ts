// Types the web app's own modules share (TKT-134, ADR-0011). Type-only: nothing here is served or changes what
// runs. API shapes are in api.d.ts; these are the UI's internal structures, used through JSDoc.

/** A role, read from a name (people.js FACE_ROLES): id, name pattern (null for "a person"), label, shirt colour. */
export type Role = [id: string, pattern: RegExp | null, label: string, shirt: string];

/** Who did something, read from an Attribution (api.js actorOf, TKT-320): `label` is the text to show; `account`
 * says the row is drawn by its principal (a person, or a service token not showing an agent's name); `key`
 * identifies (the principal when `account`, else the agent's name); `token` names the service token, '' if none. */
export interface Actor {
  key: string;
  label: string;
  account: boolean;
  token: string;
}

/** Who a name is (people.js personOf): the role, the display name ('' when the face says it), the slug. */
export interface PersonInfo {
  role: Role;
  display: string;
  slug?: string;
}

/** The traits a drawn face is made of (faces.js faceTraits); numbers index the palettes in faces.js. */
export interface FaceTraits {
  role: Role;
  look: string;
  skin: number;
  style: number;
  hair: number;
  glasses: number;
  beard: boolean;
  bg: number;
  mouth: number;
  eyes: number;
}

/** One person on the board (faces.js buildAvatars): unique initials, a colour and a face. */
export interface Avatar {
  label: string;
  color: string;
  face: FaceTraits;
}

/** An epic's progress (board.js buildEpicIndex, TKT-23). */
export interface EpicSummary {
  key: string;
  id: string | undefined;
  title: string;
  status: string;
  done: number;
  total: number;
  active: number;
}
