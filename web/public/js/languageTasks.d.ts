export const languageTask: string;
export function taskFeed(container: HTMLElement, send: (message: object) => void, host?: boolean):
  (frame: {tasks: Array<{id: string; description: string; phase: string; revision: number;
    approved: number; required: number; my_vote: boolean; mine: boolean}>; error?: string}) => void;
