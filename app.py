import os
from datetime import datetime
from bson.objectid import ObjectId
from flask import Flask, render_template, request, redirect, url_for, session, g, jsonify
from pymongo import MongoClient
import itertools

app = Flask(__name__)
app.secret_key = 'weekenders_secret_key'  # Needed for session cookies

# MongoDB Configuration
MONGO_URI = os.environ.get('MONGO_URI', 'mongodb://localhost:27017/')
client = MongoClient(MONGO_URI)
db = client['weekenders_db']

# Collections
players_col = db['players']
sessions_col = db['sessions']

# --- Helpers ---

def get_session():
    """Get the current active session document based on cookie or defaults to latest."""
    session_id = session.get('current_session_id')
    if session_id:
        return sessions_col.find_one({'_id': ObjectId(session_id)})
    
    # Default: Get the most recent session
    latest = sessions_col.find_one(sort=[('date', -1)])
    return latest

def create_session(name=None):
    if not name:
        name = datetime.now().strftime("%b %d %Y")
    
    new_session = {
        'date': datetime.now(),
        'name': name,
        'teams': [],   # List of {id, p1_id, p2_id, name, stats}
        'matches': []  # List of {id, t1_id, t2_id, score1, score2, played}
    }
    result = sessions_col.insert_one(new_session)
    return str(result.inserted_id)

# --- Routes ---

@app.before_request
def load_session():
    g.current_session = get_session()
    # List all sessions for the switcher
    g.all_sessions = list(sessions_col.find({}, {'name': 1, 'date': 1}).sort('date', -1))

@app.route('/')
def index():
    if not g.current_session:
        return redirect(url_for('manage_sessions'))
    
    # Sort teams by Points -> Wins -> Win % (simplified to Points -> Wins)
    teams = sorted(g.current_session.get('teams', []), 
                   key=lambda x: (x['stats']['points'], x['stats']['wins']), reverse=True)
    
    # Recent Matches
    matches = g.current_session.get('matches', [])
    played_matches = [m for m in matches if m.get('played')]
    played_matches.sort(key=lambda x: x.get('timestamp', datetime.min), reverse=True) # Assuming timestamp added on play, else generic order
    
    return render_template('index.html', leaderboard=teams, recent_matches=played_matches[:10])

@app.route('/sessions', methods=['GET', 'POST'])
def manage_sessions():
    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'new':
            name = request.form.get('name')
            sid = create_session(name)
            session['current_session_id'] = sid
            return redirect(url_for('teams'))
        elif action == 'switch':
            sid = request.form.get('session_id')
            session['current_session_id'] = sid
            return redirect(url_for('index'))
            
    return render_template('sessions.html')

@app.route('/players', methods=['GET', 'POST'])
def players():
    if request.method == 'POST':
        action = request.form.get('action')
        name = request.form.get('name')
        if action == 'add' and name:
            players_col.insert_one({'name': name, 'created_at': datetime.now()})
        elif action == 'edit':
            pid = request.form.get('id')
            players_col.update_one({'_id': ObjectId(pid)}, {'$set': {'name': name}})
        elif action == 'delete':
            pid = request.form.get('id')
            players_col.delete_one({'_id': ObjectId(pid)})
            
        return redirect(url_for('players'))

    all_players = list(players_col.find().sort('name', 1))
    return render_template('players.html', players=all_players)

@app.route('/teams', methods=['GET', 'POST'])
def teams():
    if not g.current_session:
        return redirect(url_for('manage_sessions'))

    if request.method == 'POST':
        action = request.form.get('action')
        
        if action == 'delete':
            team_id = request.form.get('team_id')
            
            # Remove team
            sessions_col.update_one(
                {'_id': g.current_session['_id']},
                {'$pull': {'teams': {'id': team_id}}}
            )
            
            # Remove all matches involving this team
            sessions_col.update_one(
                {'_id': g.current_session['_id']},
                {'$pull': {'matches': {'$or': [{'t1_id': team_id}, {'t2_id': team_id}]}}}
            )
            
            # Recalculate stats to be safe
            recalculate_stats(g.current_session['_id'])
            
        else:
            # Create Team (Default)
            p1_id = request.form.get('p1')
            p2_id = request.form.get('p2')
            
            # Get player names for the team name
            p1 = players_col.find_one({'_id': ObjectId(p1_id)})
            p2 = players_col.find_one({'_id': ObjectId(p2_id)})
            
            if p1 and p2:
                team_id = str(ObjectId())
                new_team = {
                    'id': team_id,
                    'p1_id': str(p1['_id']),
                    'p2_id': str(p2['_id']),
                    'name': f"{p1['name']} & {p2['name']}",
                    'stats': {'wins': 0, 'losses': 0, 'played': 0, 'points': 0}
                }
                
                # Add team to session
                sessions_col.update_one(
                    {'_id': g.current_session['_id']},
                    {'$push': {'teams': new_team}}
                )
                
                # Generate Fixtures: Against all existing teams in this session
                generate_fixtures(g.current_session['_id'], new_team)
            
        return redirect(url_for('teams'))

    current_teams = g.current_session.get('teams', [])
    
    # Filter available players (logic: can be reused? User requested: "already used palyer should not be shown")
    used_player_ids = set()
    for t in current_teams:
        used_player_ids.add(t['p1_id'])
        used_player_ids.add(t['p2_id'])
        
    all_players = list(players_col.find().sort('name', 1))
    available_players = [p for p in all_players if str(p['_id']) not in used_player_ids]
    
    return render_template('teams.html', teams=current_teams, players=available_players)

def generate_fixtures(session_id, new_team):
    session_doc = sessions_col.find_one({'_id': session_id})
    existing_teams = session_doc.get('teams', [])
    
    new_matches = []
    for team in existing_teams:
        if team['id'] == new_team['id']: continue
        
        match = {
            'id': str(ObjectId()),
            't1_id': new_team['id'],
            't1_name': new_team['name'],
            't2_id': team['id'],
            't2_name': team['name'],
            'score1': 0,
            'score2': 0,
            'played': False
        }
        new_matches.append(match)
        
    if new_matches:
        sessions_col.update_one(
            {'_id': session_id},
            {'$push': {'matches': {'$each': new_matches}}}
        )

@app.route('/matches', methods=['GET', 'POST'])
def matches():
    if not g.current_session:
        return redirect(url_for('manage_sessions'))
        
    if request.method == 'POST':
        action = request.form.get('action') 
        
        if action == 'undo':
            match_id = request.form.get('match_id')
            sessions_col.update_one(
                {'_id': g.current_session['_id'], 'matches.id': match_id},
                {'$set': {
                    'matches.$.score1': 0,
                    'matches.$.score2': 0,
                    'matches.$.played': False,
                    'matches.$.timestamp': None 
                }}
            )
            recalculate_stats(g.current_session['_id'])
            return redirect(url_for('matches'))
            
        else: 
            # Default to Scoring
            match_id = request.form.get('match_id')
            s1 = int(request.form.get('score1'))
            s2 = int(request.form.get('score2'))
            
            # Update match in the array
            sessions_col.update_one(
                {'_id': g.current_session['_id'], 'matches.id': match_id},
                {'$set': {
                    'matches.$.score1': s1,
                    'matches.$.score2': s2,
                    'matches.$.played': True,
                    'matches.$.timestamp': datetime.now()
                }}
            )
            
            # Recalculate stats for the whole session (easiest way to ensure consistency)
            recalculate_stats(g.current_session['_id'])
            
            return redirect(url_for('matches'))

    matches_list = g.current_session.get('matches', [])
    upcoming = [m for m in matches_list if not m.get('played')]
    played = [m for m in matches_list if m.get('played')]
    # Sort played by reverse time if available, or just keeping order
    played.reverse() 
    
    return render_template('matches.html', upcoming=upcoming, played=played)

def recalculate_stats(session_id):
    # Pull fresh session
    sess = sessions_col.find_one({'_id': session_id})
    teams = sess.get('teams', [])
    matches = sess.get('matches', [])
    
    # Reset stats
    team_map = {t['id']: {'wins': 0, 'losses': 0, 'played': 0, 'points': 0} for t in teams}
    
    for m in matches:
        if m.get('played'):
            t1 = team_map.get(m['t1_id'])
            t2 = team_map.get(m['t2_id'])
            
            if t1 and t2:
                t1['played'] += 1
                t2['played'] += 1
                
                s1 = m.get('score1', 0)
                s2 = m.get('score2', 0)
                
                if s1 > s2:
                    t1['wins'] += 1
                    t1['points'] += 3
                    t2['losses'] += 1
                elif s2 > s1:
                    t2['wins'] += 1
                    t2['points'] += 3
                    t1['losses'] += 1
                else:
                    t1['points'] += 1
                    t2['points'] += 1
    
    # Save back to DB
    for t in teams:
        stats = team_map.get(t['id'])
        if stats:
            t['stats'] = stats
            
    sessions_col.update_one({'_id': session_id}, {'$set': {'teams': teams}})

import google.generativeai as genai
import markdown

# Configure Gemini
GENAI_API_KEY = os.environ.get('GEMINI_API_KEY')
if GENAI_API_KEY:
    genai.configure(api_key=GENAI_API_KEY)

@app.route('/analyze', methods=['POST'])
def analyze_session():
    if not g.current_session:
        return jsonify({'error': 'No active session'}), 400
        
    # Check Passkey
    passkey = request.json.get('passkey') if request.is_json else None
    required_key = os.environ.get('AI_PASSKEY')
    
    if required_key and passkey != required_key:
        return jsonify({'error': 'Incorrect Passkey. Access Denied.'}), 401
        
    if not GENAI_API_KEY:
        return jsonify({'error': 'Top secret AI key missing! Check with admin.'}), 400

    # Gather Context
    teams = sorted(g.current_session.get('teams', []), 
                   key=lambda x: (x['stats']['points'], x['stats']['wins']), reverse=True)
    matches = g.current_session.get('matches', [])
    played = [m for m in matches if m.get('played')]
    
    # Construct Prompt
    prompt = f"""
    Analyze this badminton session for the 'Weekenders' group.
    
    **Standings:**
    {[f"{t['name']}: {t['stats']['wins']}W-{t['stats']['losses']}L ({t['stats']['points']} pts)" for t in teams]}
    
    **Recent Matches:**
    {[f"{m['t1_name']} vs {m['t2_name']}: {m['score1']}-{m['score2']}" for m in played[-10:]]}
    
    Provide a fun, professional summary (max 150 words). 
    Highlight the table toppers, any surprising upsets, and a "Player/Team of the Day".
    Use bolding for names.
    """
    
    try:
        model = genai.GenerativeModel('gemini-2.0-flash')
        response = model.generate_content(prompt)
        # Convert Markdown to HTML for safe display
        html_content = markdown.markdown(response.text)
        return jsonify({'analysis': html_content})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=5000)
