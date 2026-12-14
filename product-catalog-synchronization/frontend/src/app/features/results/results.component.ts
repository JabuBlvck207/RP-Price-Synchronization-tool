import { Component, OnInit, inject, signal } from '@angular/core';
import { CommonModule } from '@angular/common';
import { ActivatedRoute, RouterLink } from '@angular/router';
import { MatCardModule } from '@angular/material/card';
import { MatButtonModule } from '@angular/material/button';
import { MatIconModule } from '@angular/material/icon';
import { MatTabsModule } from '@angular/material/tabs';
import { MatTableModule } from '@angular/material/table';
import { MatChipsModule } from '@angular/material/chips';
import { MatProgressSpinnerModule } from '@angular/material/progress-spinner';
import { MatSnackBar, MatSnackBarModule } from '@angular/material/snack-bar';
import { ApiService } from '../../core/services/api.service';
import {
  JobResponse,
  JobResults,
  ReconciliationStats,
  ReviewItem,
} from '../../core/models/reconciliation.models';

@Component({
  selector: 'app-results',
  standalone: true,
  imports: [
    CommonModule,
    RouterLink,
    MatCardModule,
    MatButtonModule,
    MatIconModule,
    MatTabsModule,
    MatTableModule,
    MatChipsModule,
    MatProgressSpinnerModule,
    MatSnackBarModule,
  ],
  template: `
    <div class="results">
      @if (loading()) {
        <div class="loading">
          <mat-spinner></mat-spinner>
          <p>Loading results...</p>
        </div>
      } @else if (error()) {
        <mat-card class="error-card">
          <mat-icon>error</mat-icon>
          <p>{{ error() }}</p>
          <a mat-button routerLink="/dashboard">Back to Dashboard</a>
        </mat-card>
      } @else {
        <div class="header">
          <div>
            <h1>Reconciliation Results</h1>
            <p class="job-id">{{ jobId }}</p>
          </div>
          <div class="header-actions">
            <a mat-stroked-button routerLink="/sync">
              <mat-icon>add</mat-icon>
              New Sync
            </a>
          </div>
        </div>

        <!-- Stats grid -->
        @if (stats(); as s) {
          <div class="summary-title">Synchronization output</div>
          <div class="output-stats">
            <mat-card class="output-stat">
              <div class="num">{{ s.supplier_products | number }}</div>
              <div class="lbl">Products processed</div>
            </mat-card>
            <mat-card class="output-stat exact">
              <div class="num">{{ (s.exact_sku_matches || 0) | number }}</div>
              <div class="lbl">Exact SKU matches</div>
            </mat-card>
            <mat-card class="output-stat fuzzy">
              <div class="num">{{ (s.fuzzy_sku_and_name_matches || 0) | number }}</div>
              <div class="lbl">Fuzzy SKU &amp;&amp; Name</div>
            </mat-card>
            <mat-card class="output-stat fuzzy">
              <div class="num">{{ (s.fuzzy_sku_or_name_matches || 0) | number }}</div>
              <div class="lbl">Fuzzy SKU OR Name</div>
            </mat-card>
            <mat-card class="output-stat warning">
              <div class="num">{{ s.unmatched | number }}</div>
              <div class="lbl">Unmatched products</div>
            </mat-card>
            <mat-card class="output-stat danger">
              <div class="num">{{ (s.conflicting_matches || 0) | number }}</div>
              <div class="lbl">Conflicting matches</div>
            </mat-card>
            <mat-card class="output-stat included">
              <div class="num">{{ (s.products_in_output || 0) | number }}</div>
              <div class="lbl">Products included in output</div>
            </mat-card>
          </div>

          <div class="stats-grid">
            <mat-card class="stat" style="--c:#8b5cf6">
              <div class="num">{{ s.woobe_products | number }}</div>
              <div class="lbl">WOOBE Products</div>
            </mat-card>
            <mat-card class="stat" style="--c:#22c55e">
              <div class="num">{{ s.existing | number }}</div>
              <div class="lbl">Matched / Existing</div>
            </mat-card>
            <mat-card class="stat" style="--c:#f59e0b">
              <div class="num">{{ s.price_changed | number }}</div>
              <div class="lbl">Price Changes</div>
            </mat-card>
            <mat-card class="stat" style="--c:#06b6d4">
              <div class="num">{{ s.new_products | number }}</div>
              <div class="lbl">New Products</div>
            </mat-card>
            <mat-card class="stat" style="--c:#ef4444">
              <div class="num">{{ s.potentially_discontinued | number }}</div>
              <div class="lbl">Potentially Discontinued</div>
            </mat-card>
            <mat-card class="stat" style="--c:#a855f7">
              <div class="num">{{ s.duplicate_skus | number }}</div>
              <div class="lbl">Duplicate SKUs</div>
            </mat-card>
            <mat-card class="stat" style="--c:#64748b">
              <div class="num">{{ s.review_required | number }}</div>
              <div class="lbl">Review Required</div>
            </mat-card>
          </div>

          <div class="meta-row">
            <span>Processing time: <strong>{{ s.processing_time_seconds }}s</strong></span>
            <span>Unchanged: <strong>{{ s.unchanged | number }}</strong></span>
          </div>
        }

        @if (reviews().length) {
          <mat-card class="reviews-card">
            <h2>Review Price Changes</h2>
            <div class="review-table-wrap">
              <table class="review-table">
                <thead>
                  <tr>
                    <th>Supplier SKU</th>
                    <th>WOOBE SKU</th>
                    <th>Supplier price</th>
                    <th>Current price</th>
                    <th>Review reason</th>
                    <th>Action</th>
                  </tr>
                </thead>
                <tbody>
                  @for (review of reviews(); track review.supplier_row_index) {
                    <tr>
                      <td>{{ review.supplier_sku || '—' }}<small>{{ review.supplier_title }}</small></td>
                      <td>{{ review.woobe_sku || 'No unique match' }}<small>{{ review.woobe_title }}</small></td>
                      <td>{{ review.supplier_regular_price ?? '—' }}</td>
                      <td>{{ review.woobe_regular_price ?? '—' }}</td>
                      <td class="review-reason">{{ review.reason }}</td>
                      <td>
                        <button
                          mat-stroked-button
                          [disabled]="!review.can_approve || approvingRows().includes(review.supplier_row_index)"
                          (click)="approveReview(review)">
                          <mat-icon>check</mat-icon>
                          Approve price
                        </button>
                        @if (!review.can_approve) {
                          <small class="not-approvable">Needs a unique WOOBE match and a supplier price.</small>
                        }
                      </td>
                    </tr>
                  }
                </tbody>
              </table>
            </div>
          </mat-card>
        }

        <!-- Downloads -->
        <mat-card class="downloads">
          <h2>Download Reports</h2>
          <div class="dl-grid">
            @for (f of downloadFiles; track f.name) {
              <a mat-stroked-button [href]="downloadUrl(f.name)" target="_blank">
                <mat-icon>download</mat-icon>
                {{ f.label }}
              </a>
            }
          </div>
        </mat-card>

        <!-- Sample matches -->
        @if (results()?.matches_sample?.length) {
          <mat-card class="matches-card">
            <div class="section-heading">
              <h2>Matched Products</h2>
              @if (results()?.matching_method; as method) {
                <span class="method-badge">{{ method.replace('_', ' ') }}</span>
              }
            </div>
            <table mat-table [dataSource]="results()!.matches_sample" class="match-table">
              <ng-container matColumnDef="sku">
                <th mat-header-cell *matHeaderCellDef>SKU</th>
                <td mat-cell *matCellDef="let m">{{ m.supplier_sku || '—' }}</td>
              </ng-container>
              <ng-container matColumnDef="title">
                <th mat-header-cell *matHeaderCellDef>Title</th>
                <td mat-cell *matCellDef="let m">{{ m.supplier_title || '—' }}</td>
              </ng-container>
              <ng-container matColumnDef="match_type">
                <th mat-header-cell *matHeaderCellDef>Match Type</th>
                <td mat-cell *matCellDef="let m">
                  <span class="chip">{{ m.matched_by || m.match_type }}</span>
                </td>
              </ng-container>
              <ng-container matColumnDef="confidence">
                <th mat-header-cell *matHeaderCellDef>Confidence</th>
                <td mat-cell *matCellDef="let m">{{ m.confidence | number: '1.0-1' }}%</td>
              </ng-container>
              <ng-container matColumnDef="status">
                <th mat-header-cell *matHeaderCellDef>Status</th>
                <td mat-cell *matCellDef="let m">
                  <span class="status" [attr.data-status]="m.status">{{ m.status }}</span>
                </td>
              </ng-container>

              <tr mat-header-row *matHeaderRowDef="displayedColumns"></tr>
              <tr mat-row *matRowDef="let row; columns: displayedColumns"></tr>
            </table>
          </mat-card>
        }
      }
    </div>
  `,
  styles: [
    `
      .loading, .error-card {
        display: flex;
        flex-direction: column;
        align-items: center;
        gap: 12px;
        padding: 64px;
        color: #64748b;
      }
      .header {
        display: flex;
        justify-content: space-between;
        align-items: flex-start;
        margin-bottom: 24px;
      }
      h1 { margin: 0; font-size: 1.75rem; font-weight: 600; }
      .job-id { font-family: monospace; color: #64748b; margin: 4px 0 0; }
      .stats-grid {
        display: grid;
        grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
        gap: 12px;
        margin-bottom: 16px;
      }
      .summary-title {
        margin: 0 0 12px;
        color: #334155;
        font-size: 1.05rem;
        font-weight: 600;
      }
      .output-stats {
        display: grid;
        grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
        gap: 12px;
        margin-bottom: 20px;
      }
      .output-stat {
        min-height: 100px;
        padding: 16px;
        border: 1px solid #e2e8f0;
        box-shadow: none !important;
      }
      .output-stat .num { color: #0f172a; font-size: 1.65rem; font-weight: 700; }
      .output-stat .lbl { margin-top: 5px; color: #64748b; font-size: .78rem; }
      .output-stat.exact { border-top: 3px solid #2563eb; }
      .output-stat.fuzzy { border-top: 3px solid #7c3aed; }
      .output-stat.warning { border-top: 3px solid #d97706; }
      .output-stat.danger { border-top: 3px solid #dc2626; }
      .output-stat.included { border-top: 3px solid #059669; }
      .stat {
        padding: 16px;
        text-align: center;
        border-top: 3px solid var(--c);
      }
      .stat .num {
        font-size: 1.75rem;
        font-weight: 700;
        color: var(--c);
      }
      .stat .lbl {
        font-size: 0.75rem;
        color: #64748b;
        margin-top: 4px;
      }
      .meta-row {
        display: flex;
        gap: 24px;
        margin-bottom: 24px;
        color: #64748b;
        font-size: 0.875rem;
      }
      .downloads, .matches-card {
        padding: 20px;
        margin-bottom: 20px;
      }
      .downloads h2, .matches-card h2 {
        margin: 0 0 16px;
        font-size: 1.1rem;
      }
      .dl-grid {
        display: flex;
        flex-wrap: wrap;
        gap: 10px;
      }
      .match-table {
        width: 100%;
      }
      .chip {
        background: #e0f2fe;
        color: #0369a1;
        padding: 2px 8px;
        border-radius: 10px;
        font-size: 0.75rem;
        font-weight: 600;
      }
      .status {
        font-size: 0.75rem;
        font-weight: 600;
        padding: 2px 8px;
        border-radius: 10px;
      }
      .status[data-status="PRICE_CHANGED"] { background: #fef3c7; color: #92400e; }
      .status[data-status="UNCHANGED"] { background: #dcfce7; color: #166534; }
      .status[data-status="NEW"] { background: #dbeafe; color: #1e40af; }
      .status[data-status="DUPLICATE_SKU"] { background: #fce7f3; color: #9d174d; }
      .status[data-status="REVIEW_REQUIRED"] { background: #fef3c7; color: #92400e; }
      .status[data-status="POTENTIALLY_DISCONTINUED"] { background: #fee2e2; color: #991b1b; }
    `,
  ],
})
export class ResultsComponent implements OnInit {
  private route = inject(ActivatedRoute);
  private api = inject(ApiService);
  private snack = inject(MatSnackBar);

  jobId = '';
  loading = signal(true);
  error = signal<string | null>(null);
  job = signal<JobResponse | null>(null);
  results = signal<JobResults | null>(null);
  stats = signal<ReconciliationStats | null>(null);
  reviews = signal<ReviewItem[]>([]);
  approvingRows = signal<number[]>([]);

  displayedColumns = ['sku', 'title', 'match_type', 'confidence', 'status'];

  downloadFiles = [
    { name: 'woocommerce_updated.csv', label: 'WooCommerce Update File' },
    { name: 'reconciliation_report.csv', label: 'Full Match Report' },
    { name: 'price_changes.csv', label: 'Price Changes' },
    { name: 'new_products.csv', label: 'New Products' },
    { name: 'potentially_discontinued.csv', label: 'Discontinued' },
    { name: 'duplicate_ids.csv', label: 'Duplicates' },
    { name: 'review_required.csv', label: 'Review Queue' },
    { name: 'reconciliation_stats.json', label: 'Stats (JSON)' },
  ];

  ngOnInit() {
    this.jobId = this.route.snapshot.paramMap.get('jobId') || '';
    if (!this.jobId) {
      this.error.set('No job ID provided');
      this.loading.set(false);
      return;
    }

    this.api.getJob(this.jobId).subscribe({
      next: (job) => {
        this.job.set(job);
        if (job.stats) this.stats.set(job.stats as ReconciliationStats);
        if (job.status === 'COMPLETED') {
          this.api.getJobResults(this.jobId).subscribe({
            next: (res) => {
              this.results.set(res);
              this.stats.set(res.stats);
              this.loading.set(false);
              this.loadReviews();
            },
            error: () => this.loading.set(false),
          });
        } else {
          this.loading.set(false);
          if (job.status !== 'COMPLETED') {
            this.error.set(`Job is ${job.status}. Results are only available for completed jobs.`);
          }
        }
      },
      error: () => {
        this.error.set('Job not found');
        this.loading.set(false);
      },
    });
  }

  downloadUrl(fileName: string): string {
    return this.api.getDownloadUrl(this.jobId, fileName);
  }

  loadReviews() {
    this.api.getJobReviews(this.jobId).subscribe({
      next: (response) => this.reviews.set(response.reviews),
      error: () => this.snack.open('Could not load review items', 'Close', { duration: 4000 }),
    });
  }

  approveReview(review: ReviewItem) {
    const rowIndex = review.supplier_row_index;
    this.approvingRows.update((rows) => [...rows, rowIndex]);
    this.api.approveJobReviews(this.jobId, [rowIndex]).subscribe({
      next: (response) => {
        this.stats.set(response.stats);
        this.reviews.set(this.reviews().filter((item) => item.supplier_row_index !== rowIndex));
        this.approvingRows.update((rows) => rows.filter((item) => item !== rowIndex));
        this.snack.open('Price approved and catalog export updated', 'Close', { duration: 4000 });
      },
      error: (error) => {
        this.approvingRows.update((rows) => rows.filter((item) => item !== rowIndex));
        this.snack.open(error.error?.detail || 'Could not approve this price', 'Close', { duration: 5000 });
      },
    });
  }
}
