import { get, post } from './http'

export type DefinitionSummary = {
  ref: string
  kind: 'published' | 'metric'
  name: string
  caption: string
  aliases: string[]
  unit: string
  edition: string
}

export type BusinessDefinition = DefinitionSummary & {
  definition: string
  calculation: string
  subject: string
  inclusion: string
  date_basis: string
  calendar: string
  grain: string
  source: string
  owner: string
  dimensions: string[]
  notes: string[]
}

export const businessDefinitions = {
  choices: (turn: string) => get<{ items: (BusinessDefinition & {option: string})[] }>(
    '/chat/turns/' + encodeURIComponent(turn) + '/definitions'),
  index: (datasource_ids: string[]) => post<{ items: DefinitionSummary[] }>('/chat/definitions', { datasource_ids }),
  describe: (datasource_ids: string[], refs: string[]) =>
    post<{ items: BusinessDefinition[] }>('/chat/definitions', { datasource_ids, refs }),
}
