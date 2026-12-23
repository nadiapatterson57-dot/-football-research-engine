"""Explicit country/tournament mapping to existing historical buckets."""
import json

# Only supported domestic competition names; unknown pairs fail closed.
# Provider tournament IDs are reported by the audit, not guessed or hard-coded.
COUNTRY_LEAGUES = {
    'england': {
        'premier league': 'Premier League', 'championship': 'Championship',
        'league one': 'League One', 'league 1': 'League One',
        'league two': 'League Two', 'league 2': 'League Two',
        'national league': 'National League',
    },
    'germany': {'bundesliga': 'Bundesliga', '2. bundesliga': '2. Bundesliga'},
    'spain': {'laliga': 'Primera Division', 'la liga': 'Primera Division',
              'primera division': 'Primera Division', 'laliga 2': 'Segunda Division',
              'la liga 2': 'Segunda Division', 'segunda division': 'Segunda Division'},
    'italy': {'serie a': 'Serie A', 'serie b': 'Serie B'},
    'france': {'ligue 1': 'Ligue 1', 'ligue 2': 'Ligue 2'},
    'netherlands': {'eredivisie': 'Eredivisie'},
    'portugal': {'liga portugal': 'Primeira Liga', 'primeira liga': 'Primeira Liga'},
    'belgium': {'pro league': 'Jupiler Pro League', 'jupiler pro league': 'Jupiler Pro League'},
    'turkey': {'super lig': 'Super Lig', 'süper lig': 'Super Lig'},
    'greece': {'super league': 'Super League'},
    'scotland': {'premiership': 'Premiership'},
    'brazil': {'brasileiro serie a': 'Campeonato Brasileiro Série A',
               'brasileiro série a': 'Campeonato Brasileiro Série A',
               'campeonato brasileiro série a': 'Campeonato Brasileiro Série A'},
}
COUNTRY_ALIASES = {'türkiye': 'turkey', 'turkiye': 'turkey', 'the netherlands': 'netherlands'}

# Exact, competition-scoped names observed in the user's database and fixtures.
TEAM_EQUIVALENTS = {'2. Bundesliga': {'1 FC Kaiserslautern': 'Kaiserslautern',
                   '1 FC Nuremberg': 'Nurnberg',
                   '1. FC Magdeburg': 'Magdeburg',
                   'Arminia Bielefeld': 'Bielefeld',
                   'Dynamo Dresden': 'Dresden',
                   'Eintracht Braunschweig': 'Braunschweig',
                   'Energie Cottbus': 'Cottbus',
                   'FC St. Pauli': 'FC St. Pauli 1910',
                   'Hannover 96': 'Hannover',
                   'Karlsruher SC': 'Karlsruhe',
                   'VfL 1899 Osnabruck': 'Osnabruck'},
 'Bundesliga': {'Hamburger SV': 'Hamburg', 'SV 07 Elversberg': 'Elversberg', 'Schalke': 'Schalke 04'},
 'Championship': {'Middlesbrough': 'Middlesbrough FC',
                  'Millwall': 'Millwall FC',
                  'Oxford United': 'Oxford',
                  'Oxford Utd': 'Oxford',
                  'Plymouth': 'Plymouth Argyle FC',
                  'Wrexham AFC': 'Wrexham'},
 'Eredivisie': {'ADO Den Haag': 'Den Haag',
                'AZ': 'AZ Alkmaar',
                'FC Groningen': 'Groningen',
                "FC Twente '65": 'FC Twente',
                'For Sittard': 'Fortuna Sittard',
                'NEC': 'NEC Nijmegen',
                'PSV': 'PSV Eindhoven',
                'SBV Excelsior': 'Excelsior Rotterdam',
                'SC Cambuur': 'Cambuur',
                'SC Telstar': 'Telstar',
                'Willem II Tilburg': 'Willem II',
                'Zwolle': 'PEC Zwolle'},
 'Jupiler Pro League': {'KV Kortrijk': 'Kortrijk',
                        'KV Waasland-Beveren': 'Beveren',
                        'KVC Westerlo': 'Westerlo',
                        'RSC Anderlecht': 'Anderlecht',
                        'Royal Antwerp FC': 'Antwerp',
                        'Royal Charleroi SC': 'Charleroi',
                        'SV Zulte Waregem': 'Waregem',
                        'St. Truidense VV': 'St Truiden',
                        'Standard Liege': 'Standard',
                        'Union Gilloise': 'St. Gilloise',
                        'Yellow-Red KV Mechelen': 'Mechelen'},
 'League One': {'Bradford City': 'Bradford',
                'Bradford City FC': 'Bradford',
                'Bristol Rovers': 'Bristol Rvs',
                'Burton Albion': 'Burton',
                'Cambridge United': 'Cambridge',
                'Cambridge Utd': 'Cambridge',
                'Leicester': 'Leicester City FC',
                'Leicester City': 'Leicester City FC',
                'MK Dons': 'Milton Keynes Dons',
                'Oxford United': 'Oxford',
                'Oxford Utd': 'Oxford',
                'Peterborough': 'Peterboro',
                'Peterborough United': 'Peterboro',
                'Sheffield Wednesday': 'Sheffield Wednesday FC',
                'Sheffield Weds': 'Sheffield Wednesday FC'},
 'League Two': {'Bradford City': 'Bradford',
                'Bradford City FC': 'Bradford',
                'Bristol Rovers': 'Bristol Rvs',
                'Cambridge United': 'Cambridge',
                'Cambridge Utd': 'Cambridge',
                'MK Dons': 'Milton Keynes Dons'},
 'Ligue 1': {'Lille OSC': 'LOSC Lille', 'Racing Club de Lens': 'RC Lens'},
 'Ligue 2': {'Sochaux-Montbeliard': 'Sochaux'},
 'National League': {'AFC Fylde': 'Fylde',
                     'AFC Hornchurch': 'Hornchurch',
                     'Aldershot Town FC': 'Aldershot',
                     'Altrincham FC': 'Altrincham',
                     'Barrow AFC': 'Barrow',
                     'Boreham Wood FC': 'Boreham Wood',
                     'Boston United FC': 'Boston Utd',
                     'Carlisle United': 'Carlisle',
                     'Eastleigh FC': 'Eastleigh',
                     'FC Halifax Town': 'Halifax',
                     'Forest Green Rovers': 'Forest Green',
                     'Gateshead FC': 'Gateshead',
                     'Harrogate Town': 'Harrogate',
                     'Hartlepool United': 'Hartlepool',
                     'Kidderminster Harriers FC': 'Kidderminster',
                     'Scunthorpe United': 'Scunthorpe',
                     'Solihull Moors FC': 'Solihull',
                     'Southend United': 'Southend',
                     'Sutton United': 'Sutton',
                     'Tamworth FC': 'Tamworth',
                     'Wealdstone FC': 'Wealdstone',
                     'Woking FC': 'Woking',
                     'Worthing FC': 'Worthing',
                     'Yeovil Town': 'Yeovil'},
 'Premiership': {'Dundee FC': 'Dundee',
                 'Falkirk FC': 'Falkirk',
                 'Heart of Midlothian FC': 'Hearts',
                 'Hibernian FC': 'Hibernian',
                 'Kilmarnock FC': 'Kilmarnock',
                 'Motherwell FC': 'Motherwell',
                 'St Mirren FC': 'St Mirren',
                 'St. Johnstone FC': 'St Johnstone'},
 'Primeira Liga': {'Alverca Futebol': 'Alverca',
                   'Braga': 'Sp Braga',
                   'Casa Pia Lisbon': 'Casa Pia AC',
                   'Estrela Amadora': 'CF Estrela da Amadora',
                   'GD Estoril Praia': 'Estoril Praia',
                   'Gil Vicente Barcelos': 'Gil Vicente FC',
                   'Maritimo Madeira': 'Maritimo',
                   'Nacional da Madeira': 'Nacional',
                   'SC Braga': 'Sp Braga',
                   'Santa Clara Azores': 'CD Santa Clara',
                   'Sport Lisboa e Benfica': 'SL Benfica',
                   'Sporting Clube de Braga': 'Sp Braga',
                   'Sporting Clube de Portugal': 'Sp Lisbon',
                   'Vitoria SC Guimaraes': 'Guimaraes',
                   'Vitória SC': 'Guimaraes'},
 'Primera Division': {'Atletico Madrid': 'Club Atlético de Madrid',
                      'Elche CF': 'Elche',
                      'Espanyol': 'RCD Espanyol de Barcelona',
                      'Malaga CF': 'Malaga',
                      'RC Deportivo de A Coruna': 'La Coruna',
                      'Racing Santander': 'Santander',
                      'Real Sociedad': 'Real Sociedad de Fútbol'},
 'Segunda Division': {'AD Ceuta': 'Ceuta',
                      'Albacete Balompie': 'Albacete',
                      'Burgos CF': 'Burgos',
                      'CD Castellon': 'Castellon',
                      'CE Sabadell FC': 'Sabadell',
                      'Club Deportivo Eldense': 'Eldense',
                      'Cordoba CF': 'Cordoba',
                      'FC Andorra': 'Andorra',
                      'Real Oviedo': 'Oviedo',
                      'Real Sociedad San Sebastian B': 'Sociedad B',
                      'Sporting Gijon': 'Sp Gijon',
                      'Tenerife CD': 'Tenerife'},
 'Serie B': {'Ascoli Calcio 1898': 'Ascoli',
             'Benevento Calcio': 'Benevento',
             'Calcio Padova': 'Padova',
             'Carrarese Calcio': 'Carrarese',
             'Cesena FC': 'Cesena',
             'FC Sudtirol Bolzano': 'Sudtirol',
             'Hellas Verona': 'Hellas Verona FC',
             'L.R. Vicenza': 'Vicenza',
             'Mantova 1911': 'Mantova',
             'Modena FC': 'Modena',
             'Palermo FC': 'Palermo',
             'SC Pisa': 'Pisa',
             'SS Arezzo': 'Arezzo',
             'Sampdoria Genoa': 'Sampdoria',
             'US Avellino': 'Avellino',
             'US Catanzaro': 'Catanzaro',
             'US Cremonese': 'Cremonese'},
 'Super League': {'AE Kifisia FC': 'Kifisia',
                  'AEK Athens': 'AEK',
                  'APO Levadiakos FC': 'Levadeiakos',
                  'Aris Thessaloniki': 'Aris',
                  'Atromitos Athinon': 'Atromitos',
                  'Olympiacos': 'Olympiakos',
                  'PAE PS Kalamata': 'Kalamata',
                  'POT Iraklis': 'Iraklis',
                  'Panaitolikos Agrinio': 'Panetolikos',
                  'Volos NPS': 'Volos NFC'},
 'Super Lig': {'Amed Sportif Faaliyetler': 'Amedspor',
               'Besiktas Istanbul': 'Besiktas',
               'Caykur Rizespor': 'Rizespor',
               'Corum FK': 'Corum',
               'Erzurumspor FK': 'Erzurumspor',
               'Fenerbahce Istanbul': 'Fenerbahce',
               'Galatasaray Istanbul': 'Galatasaray',
               'Gaziantep FK': 'Gaziantep',
               'Genclerbirligi SK': 'Genclerbirligi',
               'Goztepe Izmir': 'Goztep',
               'Istanbul BB': 'Buyuksehyr',
               'Kasimpasa Istanbul': 'Kasimpasa'}}


def fixture_identity(raw):
    """Return category name/id and tournament name/id; fail closed if absent."""
    try:
        data = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
        sport = data['sport']
        if sport.get('id') != 'sr:sport:1' and sport.get('name') != 'Football':
            return ('', '', '', '')
        category = sport['category']
        tournament = category['tournament']
        return tuple(str(x or '').strip() for x in (
            category.get('name'), category.get('id'), tournament.get('name'), tournament.get('id')))
    except (ValueError, TypeError, KeyError, AttributeError):
        return ('', '', '', '')


def fixture_history_competition(raw):
    country, category_id, tournament, tournament_id = fixture_identity(raw)
    if not country or not category_id or not tournament or not tournament_id:
        return None
    c = country.casefold()
    c = COUNTRY_ALIASES.get(c, c)
    return COUNTRY_LEAGUES.get(c, {}).get(tournament.casefold())


def canonical_history_team(competition, name):
    return TEAM_EQUIVALENTS.get(competition, {}).get(name, name)


# Team aliases V3: exact, competition-scoped fixture names.
TEAM_EQUIVALENTS.setdefault('Primera Division', {})['Athletic Bilbao'] = 'Athletic Club'
TEAM_EQUIVALENTS.setdefault('Segunda Division', {})['RC Celta Fortuna'] = 'Celta B'
TEAM_EQUIVALENTS.setdefault('Primeira Liga', {})['FC Famalicao'] = 'FC Famalicão'
