/**
 * Таблица «точка А → точка Б» — та же, что в кейсе.
 *
 * Строки приходят с сервера готовыми, вместе с напечатанными числами и ростом
 * (`shown_*`): округление, рост с нуля и пункты DR (Z74) живут в кейсе, и вторая
 * копия здесь разошлась бы с листом PDF.
 */
import { Table, Text } from '@mantine/core';

import type { ComparisonRow } from '../../api/types';

export function Comparison({ rows, note }: { rows: ComparisonRow[]; note?: string }) {
  if (rows.length === 0) {
    return (
      <Text size="sm" c="dimmed">
        Сравнивать нечего: метрики есть только в одной из точек.
      </Text>
    );
  }
  return (
    <Table.ScrollContainer minWidth={520}>
      <Table striped>
        <Table.Thead>
          <Table.Tr>
            <Table.Th>Метрика</Table.Th>
            <Table.Th>Точка А</Table.Th>
            <Table.Th>Точка Б</Table.Th>
            <Table.Th>Рост</Table.Th>
          </Table.Tr>
        </Table.Thead>
        <Table.Tbody>
          {rows.map((row) => (
            <Table.Tr key={row.subject} data-subject={row.subject}>
              <Table.Td>{row.label}</Table.Td>
              <Table.Td>{row.shown_before}</Table.Td>
              <Table.Td>{row.shown_after}</Table.Td>
              <Table.Td>{row.shown_growth}</Table.Td>
            </Table.Tr>
          ))}
        </Table.Tbody>
      </Table>
      {/*
        Пояснение стоит под таблицей, а не в сноске страницы: вопрос возникает
        ровно здесь. Владелец сравнил `client-05.example` — «стало 371 292» в
        таблице против «262 170» в конце кривой — и увидел расхождение там,
        где его нет: точка Б усредняет два месяца, а кривая рисует каждый.
        В PDF эта фраза стояла с самого начала, на экране её не было (Z32).
      */}
      {note && (
        <Text size="xs" c="dimmed" mt="xs">
          {note}
        </Text>
      )}
    </Table.ScrollContainer>
  );
}
