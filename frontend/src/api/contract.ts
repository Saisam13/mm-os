// The one interface both the real client (client.ts) and the dev fixture
// (mock.ts) implement, so every page codes against this and never against
// which one is active. See index.ts for the switch.
import type {
  AccountBulkResult, AccountCreateResult, AccountRosterRow,
  AdminEmployee, AdminGrant, AdminLlmRow, AdminService, AdminRole,
  AuditEntry, FunctionalAccount, Me, OnboardStatus, PeopleImportResult, PublicService, RoleFile,
  RoleImportPlan, ServiceToken, ServiceContract, RoleFileDraft, PersonAccess, PersonEmails,
  AdminAgent, AdminDepartment, CapabilityAssignment,
} from './types'

export interface EmployeeFilter { q?: string; dept?: string; status?: string }
export interface GrantFilter { service?: string; user?: string }
export interface AuditFilter { action?: string; actor?: string; from?: string; to?: string; limit?: number }

export interface MmosApi {
  getPublicServices(): Promise<PublicService[]>
  googleStartUrl(next: string): string
  signInWithPin(employee_code: string, pin: string): Promise<void>
  changePin(pin: string, newPin: string): Promise<void>
  logout(): Promise<void>
  getMe(): Promise<Me>
  mintServiceToken(slug: string): Promise<ServiceToken>
  onboardStatus(): Promise<OnboardStatus>
  onboard(employee_code: string, pin: string): Promise<{ ok: true; next: string }>

  admin: {
    listEmployees(f: EmployeeFilter): Promise<AdminEmployee[]>
    listDepartments(): Promise<AdminDepartment[]>
    createDepartment(payload: { name: string; key: string; erp_department?: string | null }): Promise<AdminDepartment>
    updateDepartment(id: string, patch: Partial<AdminDepartment>): Promise<AdminDepartment>
    createPerson(payload: Record<string, unknown>): Promise<{ employee: AdminEmployee; grants_created: number }>
    updateEmployee(id: string, patch: Partial<AdminEmployee>): Promise<AdminEmployee>
    deleteEmployee(id: string): Promise<void>
    setUserActive(userId: string, isActive: boolean): Promise<void>
    setPin(userId: string, pin?: string | null): Promise<{ pin: string | null }>

    // functional-mailbox accounts ("add & customize")
    listAccounts(dept?: string): Promise<FunctionalAccount[]>
    createAccount(payload: {
      email: string; department: string; role?: string
      approval_level?: string | null; platform_admin?: boolean; employee_code?: string
      active?: boolean
    }): Promise<AccountCreateResult>
    bulkAccounts(rows: AccountRosterRow[], dryRun: boolean, active?: boolean): Promise<AccountBulkResult>
    resetAccountPin(id: string): Promise<string>
    updateAccount(id: string, patch: {
      approval_level?: string | null; platform_admin?: boolean; is_active?: boolean
      department?: string; label?: string
    }): Promise<FunctionalAccount>

    listServices(): Promise<AdminService[]>
    createService(payload: Partial<AdminService>): Promise<AdminService>
    updateService(slug: string, patch: Partial<AdminService>): Promise<AdminService>
    addServiceRole(slug: string, role: { key: string; name: string; description?: string; permissions?: string[] }): Promise<AdminRole>
    updateServiceRole(slug: string, key: string, patch: { name?: string; description?: string | null; is_default?: boolean; permissions?: string[] }): Promise<AdminRole>
    deleteServiceRole(slug: string, key: string): Promise<void>
    roleFileTemplate(slug: string): Promise<{ committed: boolean; file: RoleFile }>
    exportRoleFile(slug: string): Promise<RoleFile>
    importRoleFile(slug: string, file: RoleFile, opts: { dryRun: boolean; assignMode?: 'missing' | 'all' }): Promise<RoleImportPlan>
    rotateServiceKey(slug: string): Promise<string>

    // access contract (docs/17-access-contract.md)
    checkContracts(): Promise<ServiceContract[]>
    checkContract(slug: string): Promise<ServiceContract>
    roleFileFromService(slug: string): Promise<RoleFileDraft>
    personAccess(userId: string): Promise<PersonAccess>
    getPersonEmails(employeeId: string): Promise<PersonEmails>
    setPersonEmails(employeeId: string, patch: { official?: string; personal?: string }): Promise<PersonEmails>

    listGrants(f: GrantFilter): Promise<AdminGrant[]>
    createGrant(payload: { user_id: string; slug: string; role: string; reason: string; expires_at?: string | null }): Promise<AdminGrant>
    deleteGrant(id: string): Promise<void>
    batchGrants(payload: { user_id: string; services: Array<{ service_slug: string; roles: string[]; replace?: boolean }>; reason?: string }): Promise<{ created: number; revoked: number; grants: AdminGrant[] }>
    bulkGrant(payload: { slug: string; role: string; band?: string[]; department?: string[]; preview?: boolean }): Promise<{ count: number; preview?: boolean }>

    listLlm(): Promise<AdminLlmRow[]>
    toggleLlm(slug: string, enabled: boolean, reason: string): Promise<void>

    listAudit(f: AuditFilter): Promise<AuditEntry[]>

    // people sheet: per-person accounts + access, dry run first
    peopleTemplateUrl(): string
    importPeople(file: File, opts: { dryRun: boolean; skip?: string[] }): Promise<PeopleImportResult>
    listAgents(): Promise<AdminAgent[]>
    createAgent(payload: { name: string; slug: string; kind: AdminAgent['kind']; service_id?: string | null }): Promise<AdminAgent>
    listCapabilities(): Promise<{ available: string[]; assignments: CapabilityAssignment[] }>
    grantCapability(userId: string, capability: string, scope_department_id?: string | null): Promise<void>
    revokeCapability(id: string): Promise<void>
  }
}
