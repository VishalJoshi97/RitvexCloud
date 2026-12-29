import AsyncStorage from '@react-native-async-storage/async-storage';
import { StatusBar } from 'expo-status-bar';
import React, { useCallback, useEffect, useState } from 'react';
import { ActivityIndicator, Alert, Modal, Pressable, RefreshControl, ScrollView, StyleSheet, Text, TextInput, View, useWindowDimensions } from 'react-native';
import Svg, { Circle, Line, Path, Text as SvgText } from 'react-native-svg';
import { SafeAreaView } from 'react-native-safe-area-context';

const API = (process.env.EXPO_PUBLIC_API_URL || 'http://localhost:8080').replace(/\/$/, '');
const TOKEN_KEY = 'aegis_token';
type User = { username: string; display_name: string; email: string };
type ImageItem = { id: string; image_ref: string; display_name: string; status: string; created_at: string };
type Experiment = { id: string; name: string; image_ref: string; strategy: string; workload: string; status: string; created_at: string; results?: Record<string, { avg_cpu_percent: number; avg_latency_ms: number; evaluation_score?: number }> };
type Sample = { id: number; timestamp: string; cpu_percent: number; memory_percent: number; latency_ms: number; request_rate: number; replicas: number; source: string };
type Overview = { images_registered: number; experiments_total: number; experiments_running: number; samples_total: number; host_metrics: { cpu_percent: number; memory_percent: number }; recent_scaling_events: Array<{ id: number; timestamp: string; strategy: string; previous_replicas: number; desired_replicas: number; reason: string; source: string }> };
type Page = 'Overview' | 'Images' | 'Experiments' | 'Telemetry' | 'Events';

async function request<T>(path: string, token: string | null, init?: RequestInit): Promise<T> {
  const response = await fetch(`${API}${path}`, { ...init, headers: { 'Content-Type': 'application/json', ...(token ? { Authorization: `Bearer ${token}` } : {}), ...init?.headers } });
  if (!response.ok) { let message = `Request failed (${response.status})`; try { message = (await response.json()).detail || message; } catch {} throw new Error(message); }
  if (response.status === 204) return undefined as T;
  return response.json();
}

export default function App() {
  const [token, setToken] = useState<string | null>(null);
  const [user, setUser] = useState<User | null>(null);
  const [ready, setReady] = useState(false);
  const [page, setPage] = useState<Page>('Overview');
  const [overview, setOverview] = useState<Overview | null>(null);
  const [images, setImages] = useState<ImageItem[]>([]);
  const [experiments, setExperiments] = useState<Experiment[]>([]);
  const [samples, setSamples] = useState<Sample[]>([]);
  const [refreshing, setRefreshing] = useState(false);
  const [busy, setBusy] = useState(false);
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [email, setEmail] = useState('');
  const [displayName, setDisplayName] = useState('');
  const [authMode, setAuthMode] = useState<'signin' | 'signup'>('signin');
  const [acceptedTos, setAcceptedTos] = useState(false);
  const [showTos, setShowTos] = useState(false);
  const [readTos, setReadTos] = useState(false);
  const [imageRef, setImageRef] = useState('');
  const [imageName, setImageName] = useState('');
  const [expName, setExpName] = useState('Autoscaling evaluation');
  const [expImage, setExpImage] = useState('');

  useEffect(() => { AsyncStorage.getItem(TOKEN_KEY).then(value => setToken(value)).finally(() => setReady(true)); }, []);
  const load = useCallback(async (currentToken = token) => {
    if (!currentToken) return;
    try {
      const [o, i, e, m] = await Promise.all([
        request<Overview>('/api/v1/overview', currentToken), request<ImageItem[]>('/api/v1/images', currentToken),
        request<Experiment[]>('/api/v1/experiments', currentToken), request<Sample[]>('/api/v1/metrics?limit=60', currentToken),
      ]);
      setOverview(o); setImages(i); setExperiments(e); setSamples(m); setExpImage(prev => prev || i[0]?.image_ref || '');
    } catch (error) {
      if (error instanceof Error && error.message.toLowerCase().includes('401')) { await AsyncStorage.removeItem(TOKEN_KEY); setToken(null); setUser(null); }
      else Alert.alert('API connection issue', `${error instanceof Error ? error.message : 'Could not load data'}\n\nCheck the API URL and confirm the backend is running.`);
    }
  }, [token]);
  useEffect(() => { if (!token) return; request<User>('/api/v1/auth/me', token).then(setUser).catch(async () => { await AsyncStorage.removeItem(TOKEN_KEY); setToken(null); }).finally(() => setReady(true)); void load(token); }, [token]);
  useEffect(() => { if (!token) return; const interval = setInterval(() => { void load(token); }, 8000); return () => clearInterval(interval); }, [token, load]);
  const refresh = async () => { setRefreshing(true); await load(); setRefreshing(false); };

  async function signIn() {
    if (!username || !password) return Alert.alert('Sign in', 'Enter your username and password.');
    setBusy(true);
    try { const data = await request<{ access_token: string; user: User }>('/api/v1/auth/login', null, { method: 'POST', body: JSON.stringify({ username, password }) }); await AsyncStorage.setItem(TOKEN_KEY, data.access_token); setUser(data.user); setToken(data.access_token); }
    catch (error) { Alert.alert('Sign in failed', error instanceof Error ? error.message : 'Please try again.'); }
    finally { setBusy(false); }
  }
  async function signUp() {
    if (username.trim().length < 3 || displayName.trim().length < 2 || password.length < 8 || !email.trim()) {
      return Alert.alert('Check your details', 'Use a username with at least 3 characters, a display name with 2 characters, a valid email, and a password with at least 8 characters.');
    }
    if (!acceptedTos) return Alert.alert('Terms required', 'Read and accept the Terms of Service to create an account.');
    setBusy(true);
    try {
      const data = await request<{ access_token: string; user: User }>('/api/v1/auth/register', null, { method: 'POST', body: JSON.stringify({ username: username.trim(), email: email.trim(), password, display_name: displayName.trim(), accepted_tos: true }) });
      await AsyncStorage.setItem(TOKEN_KEY, data.access_token); setUser(data.user); setToken(data.access_token);
    } catch (error) { Alert.alert('Account creation failed', error instanceof Error ? error.message : 'Please try again.'); }
    finally { setBusy(false); }
  }
  async function registerImage() {
    if (!imageRef.trim()) return Alert.alert('Image reference required', 'Enter a container image such as nginx:1.27-alpine.');
    try { await request('/api/v1/images', token, { method: 'POST', body: JSON.stringify({ image_ref: imageRef.trim(), display_name: imageName.trim() || imageRef.trim(), source: 'MANUAL' }) }); setImageRef(''); setImageName(''); await load(); Alert.alert('Registered', 'Image reference added.'); }
    catch (error) { Alert.alert('Could not register image', error instanceof Error ? error.message : 'Please try again.'); }
  }
  async function startExperiment() {
    if (!expImage) return Alert.alert('Register an image first', 'Add an image reference before starting an evaluation.');
    try {
      await request('/api/v1/experiments', token, { method: 'POST', body: JSON.stringify({ name: expName, image_ref: expImage, strategies: ['CPU', 'TREND', 'LATENCY'], workload: 'SPIKE', duration_seconds: 60, min_replicas: 1, max_replicas: 8, target_cpu: 65, target_latency: 250, sample_interval_seconds: 2, workload_port: 80, workload_path: '/', evaluation_mode: 'AUTO' }) });
      await load(); setPage('Experiments'); Alert.alert('Evaluation started', 'The backend accepted the evaluation request.');
    } catch (error) { Alert.alert('Could not start evaluation', error instanceof Error ? error.message : 'Please try again.'); }
  }
  async function signOut() { await AsyncStorage.removeItem(TOKEN_KEY); setToken(null); setUser(null); }

  if (!ready || (token && !user)) return <View style={styles.center}><StatusBar style="light" /><ActivityIndicator color={colors.cyan} /><Text style={styles.muted}>Connecting to RitvexCloud…</Text></View>;
  if (!token || !user) return <SafeAreaView style={styles.safe}><StatusBar style="light" /><ScrollView contentContainerStyle={styles.authScroll} keyboardShouldPersistTaps="handled"><View style={styles.authGlow} /><View style={styles.authCard}><Brand /><Text style={styles.authTitle}>{authMode === 'signin' ? 'Welcome back' : 'Create your account'}</Text><Text style={styles.subtitle}>{authMode === 'signin' ? 'Sign in to your evaluation workspace.' : 'Join RitvexCloud to explore autoscaling evaluations.'}</Text><View style={styles.authSwitch}><Pressable onPress={() => setAuthMode('signin')} style={[styles.authSwitchButton, authMode === 'signin' && styles.authSwitchActive]}><Text style={[styles.authSwitchText, authMode === 'signin' && styles.authSwitchTextActive]}>Sign in</Text></Pressable><Pressable onPress={() => setAuthMode('signup')} style={[styles.authSwitchButton, authMode === 'signup' && styles.authSwitchActive]}><Text style={[styles.authSwitchText, authMode === 'signup' && styles.authSwitchTextActive]}>Create account</Text></Pressable></View>
    {authMode === 'signup' && <><FieldLabel>DISPLAY NAME</FieldLabel><TextInput style={styles.input} value={displayName} onChangeText={setDisplayName} placeholder="Your name" placeholderTextColor={colors.muted} autoCapitalize="words" /><FieldLabel>EMAIL ADDRESS</FieldLabel><TextInput style={styles.input} value={email} onChangeText={setEmail} placeholder="you@example.com" placeholderTextColor={colors.muted} keyboardType="email-address" autoCapitalize="none" /></>}
    <FieldLabel>USERNAME</FieldLabel><TextInput style={styles.input} value={username} onChangeText={setUsername} autoCapitalize="none" placeholder="your_username" placeholderTextColor={colors.muted} /><FieldLabel>PASSWORD</FieldLabel><TextInput style={styles.input} value={password} onChangeText={setPassword} secureTextEntry placeholder={authMode === 'signup' ? 'At least 8 characters' : 'Password'} placeholderTextColor={colors.muted} onSubmitEditing={authMode === 'signin' ? signIn : signUp} />
    {authMode === 'signup' && <View style={styles.termsRow}><Pressable onPress={() => setAcceptedTos(value => !value)} style={[styles.checkBox, acceptedTos && styles.checkBoxOn]}><Text style={styles.checkMark}>{acceptedTos ? '✓' : ''}</Text></Pressable><Text style={styles.termsCopy}>I agree to the </Text><Pressable onPress={() => { setShowTos(true); setReadTos(false); }}><Text style={styles.termsLink}>Terms of Service</Text></Pressable></View>}
    <Button title={busy ? (authMode === 'signin' ? 'Signing in…' : 'Creating account…') : (authMode === 'signin' ? 'Sign in' : 'Create account')} onPress={authMode === 'signin' ? signIn : signUp} disabled={busy} /><Text style={styles.authFootnote}>Local evaluation platform · Your data stays with your API</Text></View></ScrollView>
    <TermsModal visible={showTos} readToEnd={readTos} onReadToEnd={() => setReadTos(true)} onClose={() => setShowTos(false)} onAccept={() => { setAcceptedTos(true); setShowTos(false); }} /></SafeAreaView>;

  return <SafeAreaView style={styles.safe}><StatusBar style="light" /><View style={styles.header}><Brand compact /><View style={styles.headerRight}><View style={styles.onlineDot} /><Text style={styles.headerStatus}>API</Text><Pressable onPress={signOut}><Text style={styles.signout}>Sign out</Text></Pressable></View></View>
    <ScrollView contentContainerStyle={styles.content} refreshControl={<RefreshControl refreshing={refreshing} onRefresh={refresh} tintColor={colors.cyan} />}>
      <Text style={styles.eyebrow}>RITVEXCLOUD / EVALUATION</Text><Text style={styles.title}>{page === 'Overview' ? 'Auto-scaling overview' : page}</Text><Text style={styles.subtitle}>Welcome, {user.display_name}. Pull down to refresh.</Text>
      {page === 'Overview' && <>
        <View style={styles.hero}><Text style={styles.heroOverline}>STRATEGY EVALUATION ENVIRONMENT</Text><Text style={styles.heroTitle}>Scale with evidence.</Text><Text style={styles.heroText}>Monitor workloads, understand scaling decisions, and compare strategy behaviour.</Text><Pressable onPress={() => setPage('Experiments')} style={{ marginTop: 16, alignSelf: 'flex-start', borderRadius: 10, backgroundColor: '#323f80', paddingHorizontal: 14, paddingVertical: 11 }}><Text style={{ color: '#f5f7ff', fontSize: 12, fontWeight: '700' }}>＋  Start an evaluation</Text></Pressable></View>
        <View style={styles.grid}><Stat label="REGISTERED IMAGES" value={overview?.images_registered ?? images.length} tone="blue" /><Stat label="EVALUATIONS" value={overview?.experiments_total ?? experiments.length} tone="violet" /><Stat label="HOST CPU" value={`${overview?.host_metrics.cpu_percent?.toFixed(1) ?? '—'}%`} tone="amber" /><Stat label="METRIC SAMPLES" value={overview?.samples_total ?? samples.length} tone="mint" /></View>
        <Section title="Runtime signal history" action={samples.length ? 'Live data' : undefined} /><LineGraph title="CPU utilization" data={chartSamples(samples)} field="cpu_percent" color={colors.cyan} suffix="%" max={100} />
        <Section title="Recent evaluations" action="View all" onAction={() => setPage('Experiments')} />{experiments.slice(0, 4).map(item => <ExperimentCard key={item.id} item={item} />)}{experiments.length === 0 && <Empty text="No evaluations yet. Add an image and start your first evaluation." />}
      </>}
      {page === 'Images' && <><Section title="Image registry" /><TextInput style={styles.input} value={imageRef} onChangeText={setImageRef} autoCapitalize="none" placeholder="nginx:1.27-alpine" placeholderTextColor={colors.muted} /><TextInput style={styles.input} value={imageName} onChangeText={setImageName} placeholder="Display name (optional)" placeholderTextColor={colors.muted} /><Button title="Register image" onPress={registerImage} />{images.map(item => <View style={styles.card} key={item.id}><Text style={styles.cardTitle}>{item.display_name}</Text><Text style={styles.cardSub}>{item.image_ref}</Text><Text style={styles.badge}>{item.status}</Text></View>)}{images.length === 0 && <Empty text="No image references registered." />}</>}
      {page === 'Experiments' && <><Section title="Start an evaluation" /><TextInput style={styles.input} value={expName} onChangeText={setExpName} placeholder="Evaluation name" placeholderTextColor={colors.muted} /><Text style={styles.label}>IMAGE REFERENCE</Text>{images.map(item => <Pressable key={item.id} onPress={() => setExpImage(item.image_ref)} style={[styles.choice, expImage === item.image_ref && styles.choiceActive]}><Text style={styles.cardTitle}>{item.display_name}</Text><Text style={styles.cardSub}>{item.image_ref}</Text></Pressable>)}<Button title="Start 60-second spike evaluation" onPress={startExperiment} disabled={!images.length} /><Text style={styles.helper}>Uses CPU, trend, and latency strategies with the backend's automatic evaluation mode.</Text><Section title="Evaluation history" />{experiments.map(item => <ExperimentCard key={item.id} item={item} />)}{experiments.length === 0 && <Empty text="No evaluations found." />}</>}
      {page === 'Telemetry' && <><View style={styles.telemetryIntro}><Text style={styles.cardSub}>Latest persisted measurements, refreshed automatically.</Text></View><LineGraph title="CPU utilization" data={chartSamples(samples)} field="cpu_percent" color={colors.cyan} suffix="%" max={100} /><LineGraph title="Response latency" data={chartSamples(samples)} field="latency_ms" color={colors.violet} suffix=" ms" /><Section title="Recent samples" />{samples.slice().sort((a, b) => Date.parse(b.timestamp) - Date.parse(a.timestamp)).map(sample => <View style={styles.card} key={sample.id}><View style={styles.row}><Text style={styles.cardTitle}>{new Date(sample.timestamp).toLocaleTimeString()}</Text><Text style={styles.badge}>{sample.source.replaceAll('_', ' ')}</Text></View><View style={styles.metricGrid}><Metric label="CPU" value={`${sample.cpu_percent.toFixed(1)}%`} /><Metric label="MEMORY" value={`${sample.memory_percent.toFixed(1)}%`} /><Metric label="LATENCY" value={`${sample.latency_ms.toFixed(1)} ms`} /><Metric label="REPLICAS" value={sample.replicas} /></View><Text style={styles.cardSub}>Request rate · {sample.request_rate.toFixed(2)}/s</Text></View>)}{samples.length === 0 && <Empty text="Metrics appear here as the API collects telemetry." />}</>}
      {page === 'Events' && <>{(overview?.recent_scaling_events || []).map(event => <View style={styles.card} key={event.id}><Text style={styles.cardTitle}>{event.strategy} · {event.previous_replicas} → {event.desired_replicas} replicas</Text><Text style={styles.cardSub}>{event.reason}</Text><Text style={styles.helper}>{new Date(event.timestamp).toLocaleString()} · {event.source}</Text></View>)}{!overview?.recent_scaling_events?.length && <Empty text="Scaling decisions will appear here during evaluations." />}</>}
      <View style={styles.footer}><Text style={styles.helper}>RitvexCloud · local evaluation platform</Text></View>
    </ScrollView><View style={styles.tabs}>{(['Overview', 'Images', 'Experiments', 'Telemetry', 'Events'] as Page[]).map((item, index) => <Pressable key={item} accessibilityRole="button" accessibilityState={{ selected: page === item }} onPress={() => setPage(item)} style={styles.tab}><Text style={[styles.tabIcon, page === item && styles.tabActive]}>{['⌂', '▦', '↗', '⌁', '⇅'][index]}</Text><Text style={[styles.tabText, page === item && styles.tabActive]}>{['Home', 'Images', 'Runs', 'Signals', 'Events'][index]}</Text></Pressable>)}</View>
  </SafeAreaView>;
}

const colors = { bg: '#070b14', panel: '#0e1623', panel2: '#111d2e', border: '#1e2d42', text: '#e7edf8', muted: '#8291a8', cyan: '#25d0df', blue: '#6975f5', green: '#18d5a2', violet: '#ad8aff', amber: '#f6b94a', mint: '#18d5a2' };
function Brand({ compact = false }: { compact?: boolean }) { return <View style={styles.brand}><View style={styles.logo}><Text style={styles.logoIcon}>☁</Text></View><View><Text style={styles.brandName}>Ritvex<Text style={{ color: colors.cyan }}>Cloud</Text></Text>{!compact && <Text style={styles.brandCaption}>EVALUATION PLATFORM</Text>}</View></View>; }
function Button({ title, onPress, disabled = false }: { title: string; onPress: () => void; disabled?: boolean }) { return <Pressable onPress={onPress} disabled={disabled} style={({ pressed }) => [styles.button, disabled && styles.buttonDisabled, pressed && !disabled && styles.buttonPressed]}><Text style={styles.buttonText}>{title}</Text></Pressable>; }
function FieldLabel({ children }: { children: string }) { return <Text style={styles.label}>{children}</Text>; }
function Stat({ label, value, tone }: { label: string; value: string | number; tone: 'blue' | 'violet' | 'amber' | 'mint' }) { return <View style={styles.stat}><View style={[styles.statAccent, { backgroundColor: colors[tone] }]} /><Text style={styles.statLabel}>{label}</Text><Text style={styles.statValue}>{value}</Text></View>; }
function Section({ title, action, onAction }: { title: string; action?: string; onAction?: () => void }) { return <View style={styles.section}><Text style={styles.sectionTitle}>{title}</Text>{action && <Pressable onPress={onAction}><Text style={styles.link}>{action}</Text></Pressable>}</View>; }
function Empty({ text }: { text: string }) { return <View style={styles.card}><Text style={styles.cardSub}>{text}</Text></View>; }
function ExperimentCard({ item }: { item: Experiment }) { return <View style={styles.card}><View style={styles.row}><Text style={styles.cardTitle} numberOfLines={1}>{item.name}</Text><Text style={styles.badge}>{item.status}</Text></View><Text style={styles.cardSub}>{item.image_ref}</Text><Text style={styles.helper}>{item.workload} · {item.strategy} · {new Date(item.created_at).toLocaleDateString()}</Text></View>; }
function Metric({ label, value }: { label: string; value: string | number }) { return <View style={styles.metric}><Text style={styles.metricLabel}>{label}</Text><Text style={styles.metricValue}>{value}</Text></View>; }
function chartSamples(samples: Sample[]) { return samples.slice().sort((a, b) => Date.parse(a.timestamp) - Date.parse(b.timestamp)).slice(-30); }
function LineGraph({ title, data, field, color, suffix, max: fixedMax }: { title: string; data: Sample[]; field: 'cpu_percent' | 'latency_ms'; color: string; suffix: string; max?: number }) {
  const { width: screenWidth } = useWindowDimensions();
  const width = Math.max(240, screenWidth - 64), height = 184, left = 34, right = 10, top = 12, bottom = 25;
  const plotWidth = width - left - right, plotHeight = height - top - bottom;
  const rawValues = data.map(item => item[field]);
  const ceiling = fixedMax ?? Math.max(10, Math.ceil((Math.max(...rawValues, 1) * 1.15) / 10) * 10);
  const points = data.map((item, index) => ({ x: left + (data.length < 2 ? plotWidth / 2 : (index / (data.length - 1)) * plotWidth), y: top + plotHeight - (Math.max(0, item[field]) / ceiling) * plotHeight }));
  const linePath = points.map((point, index) => `${index === 0 ? 'M' : 'L'} ${point.x} ${point.y}`).join(' ');
  const areaPath = points.length > 1 ? `${linePath} L ${points[points.length - 1].x} ${top + plotHeight} L ${points[0].x} ${top + plotHeight} Z` : '';
  const latest = data[data.length - 1]?.[field];
  return <View style={styles.chartCard}><View style={styles.chartHeader}><View><Text style={styles.chartTitle}>{title}</Text><Text style={styles.chartCaption}>Recent measurements</Text></View><Text style={[styles.chartLatest, { color }]}>{typeof latest === 'number' ? `${latest.toFixed(1)}${suffix}` : '—'}</Text></View>
    {data.length < 2 ? <View style={styles.chartEmpty}><Text style={styles.chartEmptyText}>{data.length ? 'Collecting more samples…' : 'No telemetry samples yet'}</Text></View> : <Svg width={width} height={height}>
      {[0, 1, 2, 3].map(index => { const y = top + (plotHeight / 3) * index; return <React.Fragment key={index}><Line x1={left} y1={y} x2={width - right} y2={y} stroke={colors.border} strokeDasharray="3 5" /><SvgText x={left - 6} y={y + 3} fill={colors.muted} fontSize="9" textAnchor="end">{Math.round(ceiling * (1 - index / 3))}</SvgText></React.Fragment>; })}
      <Path d={areaPath} fill={color} fillOpacity={0.12} /><Path d={linePath} fill="none" stroke={color} strokeWidth={2.5} strokeLinejoin="round" strokeLinecap="round" />
      <Circle cx={points[points.length - 1].x} cy={points[points.length - 1].y} r={4} fill={color} stroke={colors.panel} strokeWidth={2} />
      <SvgText x={left} y={height - 5} fill={colors.muted} fontSize="9">{new Date(data[0].timestamp).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}</SvgText><SvgText x={width - right} y={height - 5} fill={colors.muted} fontSize="9" textAnchor="end">{new Date(data[data.length - 1].timestamp).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}</SvgText>
    </Svg>}
  </View>;
}
function TermsModal({ visible, readToEnd, onReadToEnd, onClose, onAccept }: { visible: boolean; readToEnd: boolean; onReadToEnd: () => void; onClose: () => void; onAccept: () => void }) {
  return <Modal visible={visible} animationType="slide" transparent onRequestClose={onClose}><View style={styles.modalBackdrop}><View style={styles.termsModal}><View style={styles.modalHeader}><View><Text style={styles.modalTitle}>Terms of Service</Text><Text style={styles.modalSubtitle}>RitvexCloud Platform · October 2026</Text></View><Pressable accessibilityRole="button" onPress={onClose}><Text style={styles.modalClose}>✕</Text></Pressable></View>
    <ScrollView style={styles.termsScroll} onScroll={event => { const { contentOffset, contentSize, layoutMeasurement } = event.nativeEvent; if (contentOffset.y + layoutMeasurement.height >= contentSize.height - 24) onReadToEnd(); }} scrollEventThrottle={80}>
      <Text style={styles.termsHeading}>1. Acceptance of Terms</Text><Text style={styles.termsBody}>By accessing or using the RitvexCloud platform (“Platform”), you agree to be bound by these Terms of Service. If you do not agree, do not use the Platform.</Text>
      <Text style={styles.termsHeading}>2. Use of Platform</Text><Text style={styles.termsBody}>The Platform is designed exclusively for evaluation and research of auto-scaling strategies in controlled, local environments. You agree not to deploy or manage production workloads without appropriate review, access or interfere with systems you are not authorised to use, violate applicable laws or regulations, or transmit malicious code or content.</Text>
      <Text style={styles.termsHeading}>3. Data and Privacy</Text><Text style={styles.termsBody}>Data collected by the Platform—including container metrics, experiment results, and user account information—is stored locally by the configured API. Credentials are hashed using bcrypt and are never stored in plain text. The project contributors are not responsible for data loss caused by hardware failure or improper shutdown.</Text>
      <Text style={styles.termsHeading}>4. Intellectual Property</Text><Text style={styles.termsBody}>All software, documentation, and assets provided with RitvexCloud remain the property of the project contributors. You are granted a non-exclusive, non-transferable licence to use the Platform for evaluation and research purposes only.</Text>
      <Text style={styles.termsHeading}>5. Disclaimer and Limitation of Liability</Text><Text style={styles.termsBody}>The Platform is provided “as is” without warranty of any kind. The authors and contributors shall not be liable for damages, data loss, or operational disruptions arising from use of the Platform. Scaling recommendations are heuristics only and should not be applied to production infrastructure without independent verification.</Text>
      <Text style={styles.termsHeading}>6. Changes to Terms</Text><Text style={styles.termsBody}>The project may modify these Terms at any time. Continued use of the Platform after changes constitutes acceptance of the revised Terms. Review this document periodically.</Text>
      <Text style={styles.termsHeading}>7. Contact</Text><Text style={styles.termsBody}>For questions about these Terms, raise an issue in the project repository or contact the research team through the appropriate channels.</Text>
      <Text style={styles.termsEnd}>{readToEnd ? '✓ You have reached the end' : 'Scroll to the end to accept'}</Text>
    </ScrollView><View style={styles.modalActions}><Button title="Close" onPress={onClose} /><Pressable disabled={!readToEnd} onPress={onAccept} style={[styles.acceptButton, !readToEnd && styles.buttonDisabled]}><Text style={styles.buttonText}>I accept</Text></Pressable></View>
  </View></View></Modal>;
}

const styles = StyleSheet.create({
  safe: { flex: 1, backgroundColor: colors.bg }, center: { flex: 1, backgroundColor: colors.bg, alignItems: 'center', justifyContent: 'center', gap: 12 },
  authScroll: { flexGrow: 1, justifyContent: 'center', padding: 22, backgroundColor: colors.bg }, authGlow: { position: 'absolute', width: 280, height: 280, borderRadius: 140, backgroundColor: '#17254b', opacity: 0.45, top: '8%', left: -130 }, authCard: { width: '100%', maxWidth: 460, alignSelf: 'center', backgroundColor: '#0b1220', borderColor: '#253554', borderWidth: 1, borderRadius: 24, padding: 24, shadowColor: '#000', shadowOpacity: 0.28, shadowRadius: 24, elevation: 9 }, authTitle: { color: colors.text, fontSize: 25, fontWeight: '800', marginTop: 26, letterSpacing: -0.5 }, authFootnote: { color: colors.muted, textAlign: 'center', fontSize: 11, marginTop: 8 }, authSwitch: { flexDirection: 'row', padding: 4, backgroundColor: '#080e19', borderRadius: 12, marginBottom: 12 }, authSwitchButton: { flex: 1, alignItems: 'center', paddingVertical: 11, borderRadius: 9 }, authSwitchActive: { backgroundColor: '#1b2850' }, authSwitchText: { color: colors.muted, fontSize: 12, fontWeight: '600' }, authSwitchTextActive: { color: '#dce4ff' },
  brand: { flexDirection: 'row', alignItems: 'center', gap: 10 }, logo: { width: 42, height: 42, borderRadius: 14, backgroundColor: '#182853', borderWidth: 1, borderColor: '#3c4d85', alignItems: 'center', justifyContent: 'center' }, logoIcon: { fontSize: 24, color: '#a5b4fc' }, brandName: { color: colors.text, fontSize: 21, fontWeight: '800', letterSpacing: -0.6 }, brandCaption: { color: colors.muted, fontSize: 9, letterSpacing: 1.5, marginTop: 2 }, subtitle: { color: colors.muted, marginTop: 8, marginBottom: 22, lineHeight: 20 },
  header: { minHeight: 62, paddingHorizontal: 18, backgroundColor: colors.bg, borderBottomWidth: 1, borderBottomColor: colors.border, flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between' }, headerRight: { flexDirection: 'row', alignItems: 'center', gap: 7 }, onlineDot: { width: 8, height: 8, borderRadius: 4, backgroundColor: colors.green }, headerStatus: { color: colors.muted, fontSize: 11, marginRight: 7 }, signout: { color: '#b9c3ff', fontSize: 12, fontWeight: '600', padding: 7 }, content: { padding: 18, paddingBottom: 28 }, eyebrow: { color: colors.cyan, fontSize: 10, letterSpacing: 1.6, fontWeight: '700', marginBottom: 8 }, title: { color: colors.text, fontSize: 26, fontWeight: '800', letterSpacing: -0.6 },
  hero: { marginTop: 12, backgroundColor: '#131d3a', borderWidth: 1, borderColor: '#2d3f72', borderRadius: 20, padding: 20, overflow: 'hidden' }, heroOverline: { color: '#b4c1ff', fontSize: 9, letterSpacing: 1, fontWeight: '800' }, heroTitle: { color: '#f2f5ff', fontSize: 23, fontWeight: '800', marginTop: 12, letterSpacing: -0.4 }, heroText: { color: '#b4bfd2', lineHeight: 20, marginTop: 7, fontSize: 13 }, grid: { flexDirection: 'row', flexWrap: 'wrap', gap: 10, marginTop: 14 }, stat: { width: '47%', minWidth: 135, flexGrow: 1, backgroundColor: colors.panel, borderColor: colors.border, borderWidth: 1, borderRadius: 15, padding: 14, overflow: 'hidden' }, statAccent: { height: 3, borderRadius: 3, marginBottom: 11, width: 26 }, statLabel: { color: colors.muted, fontSize: 9, letterSpacing: 0.8, fontWeight: '700' }, statValue: { color: colors.text, fontSize: 24, fontWeight: '800', marginTop: 7 }, section: { flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center', marginTop: 24, marginBottom: 11 }, sectionTitle: { color: colors.text, fontSize: 16, fontWeight: '700', letterSpacing: -0.2 }, link: { color: colors.cyan, fontSize: 11, fontWeight: '700' },
  card: { backgroundColor: colors.panel, borderColor: colors.border, borderWidth: 1, borderRadius: 15, padding: 14, marginBottom: 10 }, cardTitle: { color: colors.text, fontSize: 14, fontWeight: '700', flexShrink: 1 }, cardSub: { color: colors.muted, fontSize: 12, marginTop: 5, lineHeight: 18 }, badge: { overflow: 'hidden', color: '#c6ceff', backgroundColor: '#1b2850', paddingHorizontal: 9, paddingVertical: 5, borderRadius: 20, fontSize: 9, fontWeight: '700', marginLeft: 8, alignSelf: 'flex-start' }, helper: { color: colors.muted, fontSize: 11, marginTop: 9, lineHeight: 17 }, row: { flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between' }, input: { borderWidth: 1, borderColor: '#27354a', backgroundColor: '#0a111d', color: colors.text, borderRadius: 11, paddingHorizontal: 13, paddingVertical: 13, marginBottom: 10, fontSize: 14 }, label: { color: colors.muted, fontSize: 9, letterSpacing: 1.1, fontWeight: '800', marginTop: 12, marginBottom: 7 }, button: { backgroundColor: colors.blue, borderRadius: 12, padding: 15, minHeight: 50, alignItems: 'center', justifyContent: 'center', marginTop: 6, marginBottom: 8 }, buttonDisabled: { opacity: 0.42 }, buttonPressed: { opacity: 0.84, transform: [{ scale: 0.99 }] }, buttonText: { color: 'white', fontSize: 14, fontWeight: '700' }, choice: { borderWidth: 1, borderColor: colors.border, borderRadius: 12, backgroundColor: colors.panel, padding: 13, marginBottom: 8 }, choiceActive: { borderColor: colors.cyan, backgroundColor: '#10202d' }, metricGrid: { flexDirection: 'row', flexWrap: 'wrap', marginTop: 14, rowGap: 14 }, metric: { width: '50%' }, metricLabel: { color: colors.muted, fontSize: 9, letterSpacing: 1 }, metricValue: { color: colors.text, fontWeight: '700', marginTop: 4, fontSize: 15 }, telemetryIntro: { marginBottom: 6 },
  chartCard: { backgroundColor: colors.panel, borderColor: colors.border, borderWidth: 1, borderRadius: 16, padding: 14, marginBottom: 10, overflow: 'hidden' }, chartHeader: { flexDirection: 'row', justifyContent: 'space-between', alignItems: 'center', marginBottom: 8 }, chartTitle: { color: colors.text, fontSize: 13, fontWeight: '700' }, chartCaption: { color: colors.muted, fontSize: 10, marginTop: 3 }, chartLatest: { fontSize: 18, fontWeight: '800' }, chartEmpty: { height: 130, alignItems: 'center', justifyContent: 'center' }, chartEmptyText: { color: colors.muted, fontSize: 12 },
  tabs: { flexDirection: 'row', justifyContent: 'space-around', backgroundColor: '#0b121e', borderTopWidth: 1, borderTopColor: colors.border, paddingTop: 8, paddingBottom: 6 }, tab: { flex: 1, alignItems: 'center', gap: 2, paddingVertical: 3 }, tabIcon: { color: colors.muted, fontSize: 18, lineHeight: 20 }, tabText: { color: colors.muted, fontSize: 9, fontWeight: '600' }, tabActive: { color: colors.cyan }, footer: { alignItems: 'center', paddingVertical: 20 }, muted: { color: colors.muted },
  termsRow: { flexDirection: 'row', alignItems: 'center', flexWrap: 'wrap', marginTop: 10, marginBottom: 8 }, checkBox: { width: 20, height: 20, borderRadius: 5, borderWidth: 1, borderColor: '#485671', alignItems: 'center', justifyContent: 'center', marginRight: 8 }, checkBoxOn: { backgroundColor: colors.blue, borderColor: colors.blue }, checkMark: { color: '#fff', fontSize: 13, fontWeight: '800' }, termsCopy: { color: colors.muted, fontSize: 12 }, termsLink: { color: colors.cyan, fontSize: 12, fontWeight: '700' }, modalBackdrop: { flex: 1, justifyContent: 'flex-end', backgroundColor: 'rgba(0,0,0,0.68)' }, termsModal: { maxHeight: '88%', minHeight: '60%', backgroundColor: colors.panel, borderTopLeftRadius: 22, borderTopRightRadius: 22, padding: 20, borderWidth: 1, borderColor: colors.border }, modalHeader: { flexDirection: 'row', alignItems: 'center', justifyContent: 'space-between', paddingBottom: 14, borderBottomWidth: 1, borderBottomColor: colors.border }, modalTitle: { color: colors.text, fontSize: 19, fontWeight: '800' }, modalSubtitle: { color: colors.muted, fontSize: 11, marginTop: 4 }, modalClose: { color: colors.text, fontSize: 20, padding: 8 }, termsScroll: { marginVertical: 10 }, termsHeading: { color: colors.text, fontSize: 14, fontWeight: '700', marginTop: 14 }, termsBody: { color: '#a9b5c9', fontSize: 13, lineHeight: 21, marginTop: 6 }, termsEnd: { color: colors.cyan, fontSize: 12, fontWeight: '700', textAlign: 'center', paddingVertical: 22 }, modalActions: { flexDirection: 'row', gap: 10, borderTopWidth: 1, borderTopColor: colors.border, paddingTop: 12 }, acceptButton: { flex: 1, backgroundColor: colors.blue, borderRadius: 12, padding: 15, minHeight: 50, alignItems: 'center', justifyContent: 'center' }
});
