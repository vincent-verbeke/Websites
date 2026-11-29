import { Injectable, inject } from '@angular/core';
import { HttpClient, HttpHeaders } from '@angular/common/http';
import { Observable } from 'rxjs';

export interface EmailData {
  to: string[];
  subject: string;
  body_text: string;
  reply_to?: string;
  website?: string;
}

const CONTACT_FORM_API_URL = 'https://api.kubotics.ch/api/v1/public/contact-email';
const CONTACT_FORM_TOKEN = 'b4MdWYsWeOtnQAagzsCXZCvA4YMJtM1DAPPQWNBgl8w';

@Injectable({
  providedIn: 'root'
})
export class EmailService {
  private http = inject(HttpClient);

  sendEmail(data: EmailData): Observable<{ status: string }> {
    const headers = new HttpHeaders({ 'X-Form-Token': CONTACT_FORM_TOKEN });
    return this.http.post<{ status: string }>(CONTACT_FORM_API_URL, data, { headers });
  }
}
