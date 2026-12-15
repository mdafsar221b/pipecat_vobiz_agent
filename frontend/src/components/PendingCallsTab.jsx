import React, { useState, useMemo, useDeferredValue, useEffect } from 'react';
import { format } from 'date-fns';
import {
  PhoneCall,
  Download,
  Database,
  RefreshCw,
  X,
  FileSpreadsheet,
  Upload,
} from 'lucide-react';
import {
  Table,
  TableHeader,
  TableHead,
  TableBody,
  TableRow,
  TableCell,
} from './ui/table';
import { Badge } from './ui/badge';
import { Button } from './ui/button';
import { Input } from './ui/input';
import { Separator } from './ui/separator';
import { DateRangePicker } from './ui/date-range-picker';
import { StatusFacetedFilter } from './ui/faceted-filter';
import { cn } from '@/lib/utils';
import { exportToExcel } from '../utils/excelUtils';
import ExcelImportModal from './ExcelImportModal';

// Pending missed calls list from CRM with AI disposition tracking and dialer queue actions
export default function PendingCallsTab({
  crmCalls = [],
  completedCalls = [],
  campaignData = {},
  templates = [],
  selectedTemplateId = 'production_callback_conversion',
  onSelectTemplate,
  isLoadingCrm = false,
  crmError = '',
  onFetchCrmCalls,
  onQueueLeads,
  onImportCrmCalls,
  onTriggerManualDial,
  isDialingManual = false,
  searchText: externalSearchText,
  setSearchText: externalSetSearchText,
}) {
  const [startDate, setStartDate] = useState(() => new Date().toISOString().slice(0, 10));
  const [endDate, setEndDate] = useState(() => new Date().toISOString().slice(0, 10));
  const [dateRange, setDateRange] = useState(() => {
    const today = new Date();
    return { from: today, to: today };
  });
  const [internalSearchText, setInternalSearchText] = useState('');
  const searchText = externalSearchText !== undefined ? externalSearchText : internalSearchText;
  const setSearchText = externalSetSearchText || setInternalSearchText;
  const [statusFilter, setStatusFilter] = useState('all');
  const [aiFilter, setAiFilter] = useState('all');
  const [currentPage, setCurrentPage] = useState(1);
  const PAGE_SIZE = 100;
  const deferredSearchText = useDeferredValue(searchText);
  const [deselectedPhones, setDeselectedPhones] = useState(new Set());
  const [isQueueing, setIsQueueing] = useState(false);
  const [isImportModalOpen, setIsImportModalOpen] = useState(false);
  const [rangeFrom, setRangeFrom] = useState('');
  const [rangeTo, setRangeTo] = useState('');
  const selectAllRef = React.useRef(null);

  // Live in-session lookup for calls completed recently
  const completedMap = useMemo(() => {
    const map = new Map();
    for (const c of completedCalls) {
      const rawNum =
        c.phone_number ||
        (c.events || []).find((e) => e.to || e.params?.To)?.to ||
        (c.events || []).find((e) => e.params?.To)?.params?.To ||
        '';
      const num10 = String(rawNum).replace(/\D/g, '').slice(-10);
      if (num10 && !map.has(num10)) {
        map.set(num10, {
          disposition: c.disposition || 'completed',
          duration: c.duration || 0,
          call_uuid: c.call_uuid,
          created_at: c.started || c.created_at,
        });
      }
    }
    return map;
  }, [completedCalls]);

  // Resolve latest AI Voice Agent disposition for a CRM record
  const getAiCallInfo = (c) => {
    const num10 = String(c.phone_number || '').replace(/\D/g, '').slice(-10);
    if (completedMap.has(num10)) {
      return completedMap.get(num10);
    }
    if (c.ai_disposition) {
      return {
        disposition: c.ai_disposition,
        duration: c.ai_duration || 0,
        call_uuid: c.ai_call_uuid,
        created_at: c.ai_call_time,
      };
    }
    return null;
  };

  // Unique callers by default
  const sourceCalls = useMemo(() => {
    const seen = new Set();
    const result = [];
    for (const c of crmCalls) {
      const num10 = String(c.phone_number || '').replace(/\D/g, '').slice(-10);
      if (num10 && !seen.has(num10)) {
        seen.add(num10);
        result.push(c);
      } else if (!num10) {
        result.push(c);
      }
    }
    return result;
  }, [crmCalls]);

  // Tally counts across lead statuses from telephony_calls and vobiz_ai_calls
  const dispoCounts = useMemo(() => {
    const counts = {
      total: sourceCalls.length,
      pending: 0,
      attempted: 0,
      completed: 0,
      aiCalled: 0,
    };
    for (const c of sourceCalls) {
      if (c.status === 'completed' || c.status === 'resolved' || c.status === 'called') {
        counts.completed++;
      } else if (c.status === 'attempted') {
        counts.attempted++;
      } else {
        counts.pending++;
      }
      if (c.ai_called || getAiCallInfo(c)) {
        counts.aiCalled++;
      }
    }
    return counts;
  }, [sourceCalls, completedMap]);

  // Status options for CRM status faceted filter
  const statusOptions = useMemo(
    () => [
      { value: 'all', label: 'All Missed Calls', count: sourceCalls.length },
      { value: 'pending', label: 'Pending', count: dispoCounts.pending },
      { value: 'attempted', label: 'Attempted', count: dispoCounts.attempted },
      { value: 'completed', label: 'Completed', count: dispoCounts.completed },
    ],
    [sourceCalls.length, dispoCounts]
  );

  // Apply CRM status filter before computing AI Callback counts
  const statusFilteredCalls = useMemo(() => {
    if (statusFilter === 'all') return sourceCalls;
    if (statusFilter === 'pending') {
      return sourceCalls.filter((c) => (c.status || 'pending') === 'pending');
    }
    if (statusFilter === 'attempted') {
      return sourceCalls.filter((c) => c.status === 'attempted');
    }
    if (statusFilter === 'completed' || statusFilter === 'resolved' || statusFilter === 'called') {
      return sourceCalls.filter((c) => c.status === 'completed' || c.status === 'resolved' || c.status === 'called');
    }
    if (statusFilter === 'ai_called') {
      return sourceCalls.filter((c) => c.ai_called || Boolean(getAiCallInfo(c)));
    }
    return sourceCalls;
  }, [sourceCalls, statusFilter, completedMap]);

  // Options for AI Callback faceted filter
  const aiOptions = useMemo(() => {
    let called = 0;
    let notCalled = 0;
    for (const c of statusFilteredCalls) {
      if (c.ai_called || getAiCallInfo(c)) {
        called++;
      } else {
        notCalled++;
      }
    }
    return [
      { value: 'all', label: 'All AI Status', count: statusFilteredCalls.length },
      { value: 'not_called', label: 'Not Called', count: notCalled },
      { value: 'ai_called', label: 'AI Called Back', count: called },
    ];
  }, [statusFilteredCalls, completedMap]);

  // Filter calls by CRM status, AI callback status, and search text
  const filteredCalls = useMemo(() => {
    let result = statusFilteredCalls;

    if (aiFilter === 'not_called') {
      result = result.filter((c) => !(c.ai_called || Boolean(getAiCallInfo(c))));
    } else if (aiFilter === 'ai_called') {
      result = result.filter((c) => c.ai_called || Boolean(getAiCallInfo(c)));
    }

    const query = deferredSearchText.trim().toLowerCase();
    if (query) {
      result = result.filter((c) => {
        const info = getAiCallInfo(c);
        const d = (info?.disposition || '').toLowerCase();
        return (
          (c.phone_number || '').toLowerCase().includes(query) ||
          (c.customer_name || '').toLowerCase().includes(query) ||
          (c.source || '').toLowerCase().includes(query) ||
          (c.crm_disposition || '').toLowerCase().includes(query) ||
          (c.crm_callback_agent || '').toLowerCase().includes(query) ||
          d.includes(query)
        );
      });
    }

    return result;
  }, [statusFilteredCalls, aiFilter, deferredSearchText, completedMap]);

  const totalPages = Math.max(1, Math.ceil(filteredCalls.length / PAGE_SIZE));

  useEffect(() => {
    setCurrentPage(1);
  }, [statusFilter, aiFilter, deferredSearchText, crmCalls]);

  const paginatedCalls = useMemo(() => {
    const startIdx = (currentPage - 1) * PAGE_SIZE;
    return filteredCalls.slice(startIdx, startIdx + PAGE_SIZE);
  }, [filteredCalls, currentPage]);

  const selectedCalls = useMemo(() => {
    return filteredCalls.filter((c) => !deselectedPhones.has(c.phone_number));
  }, [filteredCalls, deselectedPhones]);

  const allSelected =
    filteredCalls.length > 0 &&
    filteredCalls.every((c) => !deselectedPhones.has(c.phone_number));

  // Select a slice of leads by 1-based index range [fromVal, toVal]
  const selectRange = (fromVal, toVal) => {
    if (filteredCalls.length === 0) return;

    let start = parseInt(fromVal, 10);
    let end = parseInt(toVal, 10);

    if (isNaN(start) && isNaN(end)) {
      setDeselectedPhones(new Set(sourceCalls.map((c) => c.phone_number)));
      return;
    }
    if (isNaN(start) || start <= 0) start = 1;
    if (isNaN(end) || end <= 0) end = filteredCalls.length;

    if (start > end) {
      const temp = start;
      start = end;
      end = temp;
    }

    start = Math.max(1, Math.min(start, filteredCalls.length));
    end = Math.max(start, Math.min(end, filteredCalls.length));

    const sliceStart = start - 1;
    const sliceEnd = end;
    const targetCalls = filteredCalls.slice(sliceStart, sliceEnd);
    const targetPhoneSet = new Set(targetCalls.map((c) => c.phone_number));

    const nextDeselected = new Set();
    for (const c of sourceCalls) {
      if (!targetPhoneSet.has(c.phone_number)) {
        nextDeselected.add(c.phone_number);
      }
    }
    setDeselectedPhones(nextDeselected);
  };

  // Select top N leads from filtered list
  const selectTopN = (n) => {
    setRangeFrom('1');
    setRangeTo(String(n));
    selectRange(1, n);
  };

  // Toggle selection across all currently filtered leads
  const toggleSelectAll = () => {
    if (selectedCalls.length === filteredCalls.length && filteredCalls.length > 0) {
      setRangeFrom('');
      setRangeTo('');
      selectRange(0, 0);
    } else {
      setRangeFrom('1');
      setRangeTo(String(filteredCalls.length));
      selectRange(1, filteredCalls.length);
    }
  };

  // Keep indeterminate state on header checkbox
  React.useEffect(() => {
    if (selectAllRef.current) {
      selectAllRef.current.indeterminate =
        selectedCalls.length > 0 && selectedCalls.length < filteredCalls.length;
    }
  }, [selectedCalls.length, filteredCalls.length]);

  const togglePhone = (phone) => {
    const next = new Set(deselectedPhones);
    if (next.has(phone)) {
      next.delete(phone);
    } else {
      next.add(phone);
    }
    setDeselectedPhones(next);
  };

  const handleDateRangeChange = (range) => {
    setDateRange(range);
    if (range?.from) {
      const fromStr = format(range.from, 'yyyy-MM-dd');
      setStartDate(fromStr);
      const toStr = range.to ? format(range.to, 'yyyy-MM-dd') : fromStr;
      setEndDate(toStr);
      setDeselectedPhones(new Set());
      if (range.to) {
        onFetchCrmCalls(fromStr, toStr);
      }
    }
  };

  const handleQueueSelected = async () => {
    if (selectedCalls.length === 0) {
      alert('Please select at least one call to queue.');
      return;
    }

    setIsQueueing(true);
    const leads = selectedCalls.map((c) => ({
      phone_number: c.phone_number,
      customer_name: c.customer_name && c.customer_name !== '--' ? c.customer_name : '',
      source: c.source || 'CRM Missed Call',
      call_time: c.createdAt || c.date || '',
      missed_call_date: c.date || '',
      status: c.status || '',
      callback_attempts: c.callback_attempts ?? 0,
      crm_disposition: c.crm_disposition || c.ai_disposition || '',
      notes: c.notes || c.crm_disposition || '',
    }));

    const dateRangeStr = startDate === endDate ? startDate : `${startDate} to ${endDate}`;
    const statusLabel = statusFilter !== 'all' ? ` [${statusFilter.toUpperCase()}]` : '';
    const payload = {
      leads,
      batch_name: `CRM Batch${statusLabel} (${dateRangeStr}) - ${leads.length} calls`,
      source_filter: `CRM Missed Calls (${dateRangeStr})${statusFilter !== 'all' ? ` - ${statusFilter}` : ''}`,
      template_id: selectedTemplateId,
    };

    try {
      await onQueueLeads(payload);
    } finally {
      setIsQueueing(false);
    }
  };

  // Export currently filtered or selected CRM calls to Excel
  const handleExportExcel = () => {
    const listToExport =
      selectedCalls.length > 0 && selectedCalls.length < filteredCalls.length
        ? selectedCalls
        : filteredCalls;

    if (!listToExport || listToExport.length === 0) {
      alert('No calls available to export.');
      return;
    }

    const data = listToExport.map((c, idx) => {
      const info = getAiCallInfo(c);
      const aiDisp = info?.disposition ? info.disposition.replace(/_/g, ' ').toUpperCase() : '--';
      const durationSec = info?.duration ? Math.round(info.duration) : 0;
      return {
        'S.No': idx + 1,
        'Call Time / Date': c.call_time || c.created_at || '--',
        'Customer Name': c.customer_name || 'Customer',
        'Phone Number': c.phone_number || '',
        'CRM Status': (c.status || 'pending').toUpperCase(),
        'Source': c.source || 'CRM Missed Call',
        'CRM Disposition': c.crm_disposition || '--',
        'Callback Agent': c.crm_callback_agent || '--',
        'AI Disposition': aiDisp,
        'Duration (s)': durationSec,
        'Call UUID': info?.call_uuid || c.ai_call_uuid || '--',
      };
    });

    const dateStr = startDate === endDate ? startDate : `${startDate}_to_${endDate}`;
    exportToExcel(data, `CRM_Missed_Calls_${dateStr}`, 'CRM Missed Calls');
  };

  // Render high-contrast clean slate AI disposition badge
  const renderAiBadge = (c) => {
    const info = getAiCallInfo(c);
    if (!info || !info.disposition) {
      return (
        <span className="inline-flex items-center text-[11px] font-mono text-slate-400 select-none">
          --
        </span>
      );
    }

    const d = info.disposition.toLowerCase();
    let badgeClass = 'bg-slate-100 text-slate-700 border-slate-300';
    let label = info.disposition.replace(/_/g, ' ');

    if (d === 'interested') {
      badgeClass = 'bg-emerald-50 text-emerald-700 border-emerald-300';
      label = 'Interested';
    } else if (d === 'not_interested' || d === 'declined') {
      badgeClass = 'bg-rose-50 text-rose-700 border-rose-200';
      label = 'Not Interested';
    } else if (d === 'wrong_number') {
      badgeClass = 'bg-slate-100 text-slate-700 border-slate-300';
      label = 'Wrong Number';
    } else if (d === 'no_answer') {
      badgeClass = 'bg-orange-50 text-orange-700 border-orange-300';
      label = 'No Answer';
    } else if (d === 'busy') {
      badgeClass = 'bg-amber-50 text-amber-700 border-amber-300';
      label = 'Busy';
    } else if (d === 'not_talking') {
      badgeClass = 'bg-amber-50 text-amber-800 border-amber-200';
      label = 'Not Talking';
    } else if (d === 'unclear_noise' || d === 'unclear noise') {
      badgeClass = 'bg-amber-50 text-amber-800 border-amber-200';
      label = 'Unclear / Noise';
    } else if (d === 'dropped') {
      badgeClass = 'bg-red-50 text-red-700 border-red-200';
      label = 'Dropped';
    }

    return (
      <div className="flex flex-col items-start gap-0.5">
        <span
          className={`inline-flex items-center gap-1 text-[10px] font-bold uppercase tracking-wider px-2 py-0.5 border ${badgeClass}`}
        >
          <span className="w-1.5 h-1.5 bg-current shrink-0" />
          <span>{label}</span>
        </span>
        {info.duration > 0 && (
          <span className="text-[10px] font-mono text-slate-400">
            {Math.round(info.duration)}s
          </span>
        )}
      </div>
    );
  };

  return (
    <div className="flex-1 min-h-0 flex flex-col space-y-2.5 h-full">
      {/* Official shadcn Data Table Toolbar */}
      <div className="space-y-2 shrink-0">
        <div className="flex flex-wrap items-center justify-between gap-2">
          {/* Left: Date Range, Fetch & Status Dropdown */}
          <div className="flex flex-wrap items-center gap-2">
            {/* Official shadcn Date Range Picker */}
            <DateRangePicker
              date={dateRange}
              onDateChange={handleDateRangeChange}
            />

            {/* Fetch Button */}
            <Button
              size="sm"
              variant="outline"
              onClick={() => onFetchCrmCalls(startDate, endDate)}
              disabled={isLoadingCrm}
              className="h-8 px-2.5 gap-1.5 text-xs font-medium"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${isLoadingCrm ? 'animate-spin text-[#008792]' : ''}`} />
              <span>{isLoadingCrm ? 'Fetching...' : 'Fetch'}</span>
            </Button>

            {/* CRM Status Dropdown Filter */}
            <StatusFacetedFilter
              title="Status"
              value={statusFilter}
              onChange={setStatusFilter}
              options={statusOptions}
            />

            {/* AI Callback Status Dropdown Filter */}
            <StatusFacetedFilter
              title="AI Callback"
              value={aiFilter}
              onChange={setAiFilter}
              options={aiOptions}
            />

            {/* Reset Filters Button */}
            {(statusFilter !== 'all' || aiFilter !== 'all' || searchText) && (
              <Button
                variant="ghost"
                size="sm"
                onClick={() => {
                  setStatusFilter('all');
                  setAiFilter('all');
                  setSearchText('');
                }}
                className="h-8 px-2 text-xs font-normal"
              >
                Reset
                <X className="ml-1 w-3.5 h-3.5" />
              </Button>
            )}
          </div>

          {/* Right: Excel Import/Export, Script & Queue Action */}
          <div className="flex flex-wrap items-center gap-2">
            <Button
              size="sm"
              variant="outline"
              onClick={() => setIsImportModalOpen(true)}
              className="h-8 px-2.5 gap-1.5 text-xs font-medium cursor-pointer"
              title="Import leads from Excel (.xlsx, .xls) or CSV"
            >
              <Upload className="w-3.5 h-3.5 text-[#008792]" />
              <span className="hidden sm:inline">Import Excel</span>
              <span className="sm:hidden">Import</span>
            </Button>

            <Button
              size="sm"
              variant="outline"
              onClick={handleExportExcel}
              disabled={filteredCalls.length === 0}
              className="h-8 px-2.5 gap-1.5 text-xs font-medium cursor-pointer"
              title={`Export ${selectedCalls.length > 0 && selectedCalls.length < filteredCalls.length ? `${selectedCalls.length} selected` : `${filteredCalls.length} filtered`} calls to Excel (.xlsx)`}
            >
              <FileSpreadsheet className="w-3.5 h-3.5 text-emerald-600" />
              <span className="hidden sm:inline">
                Export Excel{selectedCalls.length > 0 && selectedCalls.length < filteredCalls.length ? ` (${selectedCalls.length})` : ''}
              </span>
              <span className="sm:hidden">Export</span>
            </Button>

            <Separator orientation="vertical" className="h-4 hidden sm:block" />

            <div className="flex items-center gap-1.5 text-xs">
              <span className="text-muted-foreground text-xs hidden sm:inline">Script:</span>
              <select
                value={selectedTemplateId}
                onChange={(e) => onSelectTemplate?.(e.target.value)}
                className="h-8 rounded-md border border-input bg-background px-2.5 text-xs font-medium text-foreground outline-none cursor-pointer max-w-[180px] truncate"
              >
                {templates.map((t) => (
                  <option key={t.template_id} value={t.template_id}>
                    {t.name}
                  </option>
                ))}
              </select>
            </div>

            <Button
              size="sm"
              onClick={handleQueueSelected}
              disabled={isQueueing || selectedCalls.length === 0}
              className="h-8 gap-1.5 bg-[#008792] hover:bg-[#007680] text-white text-xs font-semibold"
            >
              <Download className="w-3.5 h-3.5" />
              <span>
                {isQueueing
                  ? 'Queueing...'
                  : `Queue to Dialer (${selectedCalls.length})`}
              </span>
            </Button>
          </div>
        </div>

        {/* Selection & Counts Sub-bar */}
        <div className="flex flex-wrap items-center justify-between gap-2 px-2.5 py-1.5 text-xs text-muted-foreground border border-border/80 bg-muted/30 rounded-md">
          <div className="flex items-center gap-2">
            <span className="font-medium text-foreground">
              {selectedCalls.length} of {filteredCalls.length} selected
            </span>
            <Separator orientation="vertical" className="h-3.5" />
            <div className="flex items-center gap-1">
              <Button
                size="xs"
                variant={allSelected ? 'secondary' : 'ghost'}
                onClick={() => selectTopN(filteredCalls.length)}
                className="h-6 px-2 text-xs font-medium"
              >
                All
              </Button>
              <Button
                size="xs"
                variant="ghost"
                onClick={() => {
                  setRangeFrom('');
                  setRangeTo('');
                  selectRange(0, 0);
                }}
                className="h-6 px-2 text-xs text-muted-foreground"
              >
                Clear
              </Button>
            </div>

            <div className="hidden sm:flex items-center gap-1 pl-1">
              <span className="text-[11px] text-muted-foreground">Range:</span>
              <Input
                type="number"
                min="1"
                max={filteredCalls.length || 1000}
                value={rangeFrom}
                onChange={(e) => setRangeFrom(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') {
                    e.preventDefault();
                    selectRange(rangeFrom, rangeTo);
                  }
                }}
                placeholder="1"
                className="w-12 h-6 px-1 text-center text-xs bg-background"
              />
              <span className="text-[11px] text-muted-foreground">to</span>
              <Input
                type="number"
                min="1"
                max={filteredCalls.length || 1000}
                value={rangeTo}
                onChange={(e) => setRangeTo(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') {
                    e.preventDefault();
                    selectRange(rangeFrom, rangeTo);
                  }
                }}
                placeholder={String(Math.min(50, filteredCalls.length || 50))}
                className="w-12 h-6 px-1 text-center text-xs bg-background"
              />
              <Button
                size="xs"
                variant="outline"
                type="button"
                onClick={() => selectRange(rangeFrom, rangeTo)}
                disabled={!rangeFrom && !rangeTo}
                className="h-6 px-1.5 text-xs font-normal"
              >
                Apply
              </Button>
            </div>
          </div>
        </div>
      </div>

      {/* Pending Calls Table using shadcn Table */}
      <div className="flex-1 min-h-0 overflow-auto border border-border rounded-lg bg-card shadow-xs">
        <Table>
          <TableHeader className="bg-muted/80 sticky top-0 z-10 backdrop-blur-xs">
            <TableRow className="hover:bg-transparent border-b">
              <TableHead className="w-8 px-2 py-1">
                <input
                  ref={selectAllRef}
                  type="checkbox"
                  checked={allSelected}
                  onChange={toggleSelectAll}
                  className="w-3.5 h-3.5 rounded border-input text-[#008792] focus:ring-0 cursor-pointer accent-[#008792]"
                />
              </TableHead>
              <TableHead className="w-8 px-2 py-1 text-muted-foreground font-mono text-[10px]">#</TableHead>
              <TableHead className="px-3 py-1.5 whitespace-nowrap text-xs font-semibold">Phone Number</TableHead>
              <TableHead className="px-3 py-1.5 whitespace-nowrap text-xs font-semibold">Name</TableHead>
              <TableHead className="px-3 py-1.5 whitespace-nowrap text-xs font-semibold">CRM Status</TableHead>
              <TableHead className="px-3 py-1.5 whitespace-nowrap text-xs font-semibold">AI Callback</TableHead>
              <TableHead className="px-3 py-1.5 whitespace-nowrap text-xs font-semibold">Date</TableHead>
              <TableHead className="px-3 py-1.5 text-right whitespace-nowrap text-xs font-semibold">Action</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {isLoadingCrm ? (
              <TableRow>
                <TableCell colSpan={8} className="text-center text-muted-foreground py-12">
                  <RefreshCw className="w-6 h-6 animate-spin text-[#008792] mx-auto mb-2" />
                  <span className="font-medium text-xs">Querying MongoDB CRM for inbound missed leads...</span>
                </TableCell>
              </TableRow>
            ) : crmError ? (
              <TableRow>
                <TableCell colSpan={8} className="text-center text-rose-600 py-8 bg-rose-50/40">
                  <span className="font-semibold text-xs">Failed to load calls from CRM: {crmError}</span>
                </TableCell>
              </TableRow>
            ) : filteredCalls.length === 0 ? (
              <TableRow>
                <TableCell colSpan={8} className="text-center text-muted-foreground py-12">
                  <span className="text-xs font-medium">
                    {crmCalls.length === 0
                      ? "Click 'Fetch' above to load missed leads from CRM."
                      : 'No calls match the current search filter.'}
                  </span>
                </TableCell>
              </TableRow>
            ) : (
              paginatedCalls.map((c, idx) => {
                const rowNumber = (currentPage - 1) * PAGE_SIZE + idx + 1;
                const isChecked = !deselectedPhones.has(c.phone_number);
                const aiInfo = getAiCallInfo(c);
                const crmStatus = c.status || 'pending';
                const isCompleted = crmStatus === 'completed' || crmStatus === 'resolved' || crmStatus === 'called';
                const isAttempted = crmStatus === 'attempted';

                return (
                  <TableRow
                    key={c.id || idx}
                    className={isChecked ? 'bg-[#008792]/5' : ''}
                  >
                    <TableCell className="w-8 px-2 py-2">
                      <input
                        type="checkbox"
                        checked={isChecked}
                        onChange={() => togglePhone(c.phone_number)}
                        className="w-3.5 h-3.5 rounded border-input text-[#008792] focus:ring-0 cursor-pointer accent-[#008792]"
                      />
                    </TableCell>
                    <TableCell className="w-8 px-2 py-2 font-mono text-[11px] text-muted-foreground whitespace-nowrap">
                      {rowNumber}
                    </TableCell>
                    <TableCell className="px-3 py-2 font-mono text-xs font-semibold text-foreground whitespace-nowrap">
                      {c.phone_number}
                    </TableCell>
                    <TableCell className="px-3 py-2 font-medium text-foreground whitespace-nowrap text-xs">
                      {c.customer_name || '--'}
                    </TableCell>
                    <TableCell className="px-3 py-2 whitespace-nowrap text-xs">
                      <Badge
                        variant="outline"
                        className={cn(
                          'text-[11px] font-medium px-2 py-0.5',
                          isCompleted
                            ? 'bg-emerald-500/10 text-emerald-700 border-emerald-500/30'
                            : isAttempted
                              ? 'bg-amber-500/10 text-amber-700 border-amber-500/30'
                              : 'bg-slate-500/10 text-slate-600 border-slate-500/25'
                        )}
                      >
                        {isCompleted
                          ? 'Completed'
                          : isAttempted
                            ? `Attempted${c.callback_attempts > 0 ? ` (${c.callback_attempts})` : ''}`
                            : 'Pending'}
                      </Badge>
                    </TableCell>
                    <TableCell className="px-3 py-2 whitespace-nowrap text-xs">
                      {c.ai_called || aiInfo ? (
                        <Badge
                          variant="outline"
                          className="text-[11px] font-medium px-2 py-0.5 bg-[#008792]/10 text-[#008792] border-[#008792]/30"
                        >
                          {(aiInfo?.disposition || c.ai_disposition || 'Called')}
                          {c.ai_attempts > 1 ? ` (${c.ai_attempts}x)` : ''}
                        </Badge>
                      ) : (
                        <span className="text-[11px] text-muted-foreground">Not Called</span>
                      )}
                    </TableCell>
                    <TableCell className="px-3 py-2 font-mono text-muted-foreground whitespace-nowrap text-xs">
                      {c.date || c.createdAt || '--'}
                    </TableCell>
                    <TableCell className="px-3 py-2 text-right whitespace-nowrap">
                      <Button
                        size="xs"
                        variant="outline"
                        onClick={() =>
                          onTriggerManualDial(
                            c.phone_number,
                            c.customer_name && c.customer_name !== '--' ? c.customer_name : '',
                            {
                              source: c.source || 'CRM Missed Call',
                              call_time: c.createdAt || c.date || '',
                              missed_call_date: c.date || '',
                              status: c.status || '',
                              callback_attempts: c.callback_attempts ?? 0,
                              crm_disposition: c.crm_disposition || c.ai_disposition || '',
                              notes: c.notes || c.crm_disposition || '',
                            }
                          )
                        }
                        disabled={isDialingManual}
                        className="h-6 gap-1 px-2 text-xs font-semibold text-[#008792]"
                      >
                        <PhoneCall className="w-3 h-3" />
                        <span>Dial</span>
                      </Button>
                    </TableCell>
                  </TableRow>
                );
              })
            )}
          </TableBody>
        </Table>
      </div>

      {/* Footer Info & Pagination */}
      <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground px-1">
        <span>
          Showing{' '}
          <strong className="text-foreground">
            {filteredCalls.length === 0 ? 0 : (currentPage - 1) * PAGE_SIZE + 1}
            –
            {Math.min(currentPage * PAGE_SIZE, filteredCalls.length)}
          </strong>{' '}
          of <strong className="text-foreground">{filteredCalls.length}</strong> filtered (
          <strong className="text-foreground">{sourceCalls.length}</strong> unique)
          {statusFilter !== 'all' && (
            <span className="text-foreground font-semibold ml-1.5">
              (Status: {statusFilter})
            </span>
          )}
        </span>

        {totalPages > 1 && (
          <div className="flex items-center gap-1.5">
            <Button
              size="xs"
              variant="outline"
              disabled={currentPage <= 1}
              onClick={() => setCurrentPage((p) => Math.max(1, p - 1))}
              className="h-6 px-2 text-xs"
            >
              Prev
            </Button>
            <span className="text-xs font-mono text-foreground px-1">
              {currentPage} / {totalPages}
            </span>
            <Button
              size="xs"
              variant="outline"
              disabled={currentPage >= totalPages}
              onClick={() => setCurrentPage((p) => Math.min(totalPages, p + 1))}
              className="h-6 px-2 text-xs"
            >
              Next
            </Button>
          </div>
        )}

        <div className="flex items-center gap-1.5 text-muted-foreground">
          <Database className="w-3.5 h-3.5" />
          <span>MongoDB CRM: <strong className="font-mono text-foreground">telephony_calls</strong></span>
        </div>
      </div>

      {/* Reusable Excel Lead Import Modal */}
      <ExcelImportModal
        isOpen={isImportModalOpen}
        onClose={() => setIsImportModalOpen(false)}
        mode="crm"
        campaignData={campaignData}
        templates={templates}
        selectedTemplateId={selectedTemplateId}
        onImportToCrm={onImportCrmCalls}
        onQueueLeads={onQueueLeads}
      />
    </div>
  );
}