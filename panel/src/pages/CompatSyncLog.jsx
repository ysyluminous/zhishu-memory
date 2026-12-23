import { useState } from 'react';
import {
  Table, Tag, Space, Typography, Button, Card, Select, Row, Col, Alert, Empty,
} from 'antd';
import { useLoad, api } from '../api';

const { Text } = Typography;

const TOOL_OPTIONS = [
  { value: '', label: '全部工具' },
  { value: 'opencode', label: 'opencode' },
  { value: 'workbuddy', label: 'WorkBuddy' },
  { value: 'catpaw', label: '妙手 CatPaw' },
];
const DIR_OPTIONS = [
  { value: '', label: '全部方向' },
  { value: 'up', label: '上行 UP' },
  { value: 'down', label: '下行 DOWN' },
];
const TOOL_NAMES = { opencode: 'opencode', workbuddy: 'WorkBuddy', catpaw: '妙手 CatPaw' };
const TOOLS = ['opencode', 'workbuddy', 'catpaw'];

function fmtBytes(n) {
  const v = Number(n || 0);
  if (v >= 1024 * 1024) return `${(v / 1024 / 1024).toFixed(2)} MB`;
  if (v >= 1024) return `${(v / 1024).toFixed(1)} KB`;
  return `${v} B`;
}

function shortAt(s) {
  return s ? String(s).replace('T', ' ').slice(0, 19) : '—';
}

function LatestCard({ tool, summary }) {
  const up = summary.find((r) => r.tool === tool && r.direction === 'up');
  const down = summary.find((r) => r.tool === tool && r.direction === 'down');
  const line = (label, r, isDown) => (
    <div style={{ marginTop: 6 }}>
      <Text type="secondary" style={{ fontSize: 12 }}>{label}：</Text>
      {r ? (
        <Space size={6} wrap>
          <Text style={{ fontSize: 12 }}>{shortAt(r.at)}</Text>
          <Tag color={r.ok ? 'green' : 'red'}>{r.ok ? '成功' : '失败'}</Tag>
          <Text style={{ fontSize: 12 }}>{r.action} · {r.count} 条 · {fmtBytes(r.bytes)}</Text>
          {isDown && r.hash ? <Text code style={{ fontSize: 11 }}>hash={r.hash}</Text> : null}
          {r.error ? <Text type="danger" style={{ fontSize: 11 }}>{r.error}</Text> : null}
        </Space>
      ) : <Text type="secondary" style={{ fontSize: 12 }}>暂无记录</Text>}
    </div>
  );
  return (
    <Card size="small" title={TOOL_NAMES[tool] || tool} style={{ height: '100%' }}>
      {line('最近上行', up, false)}
      {line('最近下行', down, true)}
    </Card>
  );
}

export default function CompatSyncLog() {
  const [tool, setTool] = useState('');
  const [direction, setDirection] = useState('');
  const log = useLoad(() => api.syncLog({ tool, direction, limit: 50 }), [tool, direction]);
  const data = log.data;

  const columns = [
    {
      title: '时间', dataIndex: 'at', width: 170,
      render: (v) => <Text style={{ fontSize: 12 }}>{shortAt(v)}</Text>,
    },
    {
      title: '方向', dataIndex: 'direction', width: 80,
      render: (v) => <Tag color={v === 'up' ? 'blue' : 'purple'}>{v === 'up' ? '上行' : '下行'}</Tag>,
    },
    {
      title: '工具', dataIndex: 'tool', width: 100,
      render: (v) => TOOL_NAMES[v] || v,
    },
    { title: '动作', dataIndex: 'action', width: 90 },
    {
      title: '目标', dataIndex: 'target', ellipsis: true,
      render: (v) => <Text type="secondary" style={{ fontSize: 11 }}>{v || '—'}</Text>,
    },
    { title: '数量', dataIndex: 'count', width: 80, align: 'right' },
    { title: '字节', dataIndex: 'bytes', width: 100, align: 'right', render: (v) => fmtBytes(v) },
    {
      title: '状态', dataIndex: 'ok', width: 80,
      render: (v) => <Tag color={v ? 'green' : 'red'}>{v ? '成功' : '失败'}</Tag>,
    },
    {
      title: 'hash / 错误', key: 'extra', width: 180, ellipsis: true,
      render: (_, r) => (r.error
        ? <Text type="danger" style={{ fontSize: 11 }}>{r.error}</Text>
        : (r.hash ? <Text code style={{ fontSize: 11 }}>{r.hash}</Text> : <Text type="secondary">—</Text>)),
    },
  ];

  if (log.error && !data) return <Empty description={String(log.error.message || log.error)} />;

  return (
    <Space direction="vertical" style={{ width: '100%' }} size={12}>
      <Alert
        type="info" showIcon
        message="上下行日志来自 mem.sync_log"
        description="Windows 本地 tools/local_sync.py（计划任务每 10 分钟）把三工具会话+记忆 MD 上行 mem、把 mem.rule active 规则写入各工具标记块；每次 up / down / dry-run 都落一条日志。"
      />

      <Row gutter={[12, 12]}>
        {TOOLS.map((t) => (
          <Col key={t} xs={24} md={8}>
            <LatestCard tool={t} summary={data?.summary || []} />
          </Col>
        ))}
      </Row>

      <Space wrap>
        <Select value={tool} onChange={setTool} options={TOOL_OPTIONS} style={{ width: 150 }} size="small" />
        <Select value={direction} onChange={setDirection} options={DIR_OPTIONS} style={{ width: 140 }} size="small" />
        <Button size="small" type="primary" loading={log.loading} onClick={log.reload}>刷新</Button>
        <Text type="secondary" style={{ fontSize: 12 }}>
          最近 {data?.rows?.length ?? 0} 条 / 展示上限 50（API 最大 200）
        </Text>
      </Space>

      <Table
        size="small"
        rowKey="id"
        loading={log.loading}
        columns={columns}
        dataSource={data?.rows || []}
        pagination={{ pageSize: 20, showSizeChanger: false }}
        scroll={{ x: 1000 }}
      />
    </Space>
  );
}
