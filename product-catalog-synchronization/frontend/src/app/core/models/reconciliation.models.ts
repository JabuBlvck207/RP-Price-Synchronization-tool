export interface SystemFieldsResponse {
  fields: string[];
}

export interface FilePreview {
  filename: string;
  source: 'supplier' | 'woobe';
  format: string;
  columns: string[];
  row_count: number;
  preview: Record<string, any>[];
  suggested_mapping: Record<string, string>;
  system_fields: string[];
  warnings?: string[];
}

export interface JobResponse {
  job_id: string;
  status: string;
  progress: number;
  message: string;
  stats?: ReconciliationStats;
  output_files: string[];
  error?: string | null;
}

export interface ReconciliationStats {
  supplier_products: number;
  woobe_products: number;
  existing: number;
  unchanged: number;
  price_changed: number;
  regular_price_changed: number;
  sale_price_changed: number;
  both_prices_changed: number;
  new_products: number;
  new_variations: number;
  potentially_discontinued: number;
  potentially_discontinued_variations: number;
  unmatched: number;
  exact_sku_matches?: number;
  fuzzy_sku_and_name_matches?: number;
  fuzzy_sku_or_name_matches?: number;
  conflicting_matches?: number;
  products_in_output?: number;
  duplicate_skus: number;
  review_required: number;
  processing_time_seconds: number;
  job_id: string;
  created_at: string;
}

export interface JobResults {
  job_id: string;
  stats: ReconciliationStats;
  new_products_count: number;
  price_changes_count: number;
  discontinued_count: number;
  review_required_count: number;
  duplicates_count: number;
  matches_sample: MatchSample[];
  unmatched_products?: MatchSample[];
  potential_matches?: MatchSample[];
  conflicts?: MatchSample[];
  matching_method?: string;
  matching_methods?: string[];
}

export interface ReviewItem {
  supplier_row_index: number;
  supplier_sku: string | null;
  supplier_title: string | null;
  supplier_regular_price: number | null;
  woobe_sku: string | null;
  woobe_title: string | null;
  woobe_regular_price: number | null;
  confidence_score: number;
  reason: string;
  can_approve: boolean;
}

export interface ReviewQueueResponse {
  job_id: string;
  reviews: ReviewItem[];
  approved_row_indices: number[];
}

export interface ReviewApprovalResponse {
  job_id: string;
  approved_row_indices: number[];
  stats: ReconciliationStats;
  output_files: string[];
}

export interface MatchSample {
  supplier_sku: string | null;
  supplier_title: string | null;
  woobe_sku?: string | null;
  woobe_title?: string | null;
  match_type: string;
  matched_by?: string;
  confidence: number;
  status: string;
}

export interface JobSummary {
  job_id: string;
  status: string;
  progress: number;
  created_at: string;
  message: string;
}

export type ColumnMapping = Record<string, string>; // source_col -> system_field
